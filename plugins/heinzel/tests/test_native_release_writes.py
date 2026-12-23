"""`sm release resume | plugin | drop` through the command tree, and their parity with the old step runner.

fixtures/release/transcripts/*.json: what the OLD script did in six scenarios, recorded 2026-11-12 23:24 CET with
`uv run python plugins/heinzel/tests/record_release_transcripts.py COPY COPY_WITH_DROP_PATCH` on copies of the old
tools (throwaway HOME, scripted gh and PyPI; nothing real was touched). The parity tests replay each scenario on the
native command with the same scripted `gh` (`steuermaschine.github.testing.FakeGh`) and compare the exit code, every
line, every `gh` call in order, and every state file afterwards. Amended by hand 2026-12-17 (bead iu93k): resume-main-red
ends with one more read, `api repos/OWNER/heinzel/actions/runs/900` (is main red only by lost self-hosted runners?), which
the old tool did not make; it is unanswered there, so the STOPPED line and every write are unchanged.
fixtures/release/receipt-0.9.40-pretag.json, tails/: real receipts of 2026-11-12, copied with `cp` (read only)."""

import json
import re
import shutil
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.github.testing import FakeGh
from steuermaschine.plugins import stack_of
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native import release as area
from steuermaschine_heinzel.native.release_lib.names import translate
from steuermaschine_heinzel.plugin import plugin

REAL = Path(__file__).parent / "fixtures" / "release"
TRANSCRIPTS = REAL / "transcripts"
SEQ = "__in_order__"
# scenario -> the native command line that equals the recorded old argument list
NATIVE = {
    "resume-main-red": ["release", "resume", "0.9.41", "--timeout", "1"],
    "absorb": ["release", "resume", "0.9.40", "--absorb", "--reason", "fixed in 0.9.41 by #812"],
    "absorb-accepted-refused": ["release", "resume", "0.9.40", "--absorb", "--reason", "fixed in 0.9.41 by #812"],
    "drop": ["release", "drop", "0.9.41", "--reason", "candidate red: Coverage, fix in #812"],
    "drop-close-pr": ["release", "drop", "0.9.41", "--reason", "candidate red: Coverage, fix in #812", "--close-pr"],
    "drop-published-refused": ["release", "drop", "0.9.41", "--reason", "candidate red: Coverage, fix in #812"],
}
STAMP = re.compile(r"20\d{6}T\d{6}Z|20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def make(tmp_path, monkeypatch, gh, reviewed=True):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(tmp_path / ".local" / "state" / "steuermaschine"))  # the state directory under this HOME
    monkeypatch.setenv("HZ_RELEASE_FLOW_DIR", str(statedir.root() / "flow"))
    monkeypatch.delenv("HZ_RELEASE_TAG_ON_MAIN", raising=False)
    (tmp_path / ".cache").mkdir(exist_ok=True)
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"release_dir": str(tmp_path / "work"), "release_core_checkout": str(tmp_path / "core"), "queue_records_dir": str(tmp_path / "records")}}, Path("."))
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=reviewed), stack, settings, _providers=fake_providers(commands=gh))


def test_compose_replacement_rejects_invalid_version_before_access(tmp_path, monkeypatch):
    gh = FakeGh()
    rt = make(tmp_path, monkeypatch, gh)
    out = invoke(rt, ["release", "replace-compose", "../escape", "--failed-run", "123", "--failed-attempt", "1",
                      "--reviewed-head", "a" * 40, "--core-source", "b" * 40, "--receipt-sha256", "c" * 64,
                      "--reason", "review: fixture"])
    assert out.exit_code == 1 and "exact release version" in out.stderr
    assert gh.calls == []


@pytest.mark.parametrize("exists", [False, True])
def test_compose_replacement_command_routes_and_releases_tail_lock(tmp_path, monkeypatch, exists):
    from steuermaschine_heinzel.native.release_lib import compose_harness

    gh = FakeGh()
    rt = make(tmp_path, monkeypatch, gh)
    path = tmp_path / "tail.json"
    if exists:
        path.write_text("{}")
    calls = []
    class Stop(Exception):
        pass
    module = SimpleNamespace(Stop=Stop, release_rejection=SimpleNamespace(InvalidRejection=ValueError),
                             tail_receipt=lambda version: path, route_to_tail=lambda version: calls.append("lock"),
                             rejection_guard=lambda version: calls.append("guard"),
                             free_tail_lock=lambda: calls.append("unlock"), RECEIPT_OVERRIDE=None)
    monkeypatch.setattr(area, "runner", lambda: module)
    monkeypatch.setattr(compose_harness, "replace", lambda *args: calls.append("replace"))
    out = invoke(rt, ["release", "replace-compose", "0.9.48", "--failed-run", "123", "--failed-attempt", "1",
                      "--reviewed-head", "a" * 40, "--core-source", "b" * 40, "--receipt-sha256", "c" * 64,
                      "--reason", "review: fixture"])
    if exists:
        assert out.exit_code == 0 and "replacement requested" in out.stdout
        assert calls == ["lock", "guard", "replace", "unlock"]
    else:
        assert out.exit_code == 1 and "tail receipt is absent" in out.stderr
        assert calls == ["unlock"]
    assert gh.calls == []


def capacity_args(version="0.9.49", mode="prepare", *extra):
    return ["release", "acceptance-capacity", version, "--mode", mode, "--failed-run", "123",
            "--failed-attempt", "1", "--receipt-sha256", "a" * 64, *extra]


@pytest.mark.parametrize(("version", "mode", "extra"), [
    ("patch", "prepare", []),
    ("0.9.49", "retry", []),
    ("0.9.49", "request", []),
    ("0.9.49", "prepare", ["--audit-sha256", "b" * 64]),
    ("0.9.49", "request", ["--audit-sha256", "short"]),
])
def test_capacity_cli_refuses_invalid_options_before_tail_access(tmp_path, monkeypatch, version, mode, extra):
    gh = FakeGh()
    rt = make(tmp_path, monkeypatch, gh)
    out = invoke(rt, capacity_args(version, mode, *extra))
    assert out.exit_code == 1 and "exact release version" in out.stderr
    assert not (statedir.root() / "release").exists()
    assert gh.calls == []


@pytest.mark.parametrize("outcome", ["prepare", "request", "recorded", "capacity-refusal", "unavailable"])
def test_capacity_cli_routes_exact_evidence_and_releases_tail(tmp_path, monkeypatch, outcome):
    from steuermaschine_heinzel.native.release_lib import acceptance_capacity
    from steuermaschine_heinzel.native.release_lib.candidate_capacity import InvalidCapacity

    gh = FakeGh()
    rt = make(tmp_path, monkeypatch, gh)
    tail = statedir.root() / "release/v0.9.49.json"
    tail.parent.mkdir(parents=True)
    tail.write_text('{"accepted": false}')
    before = tail.read_bytes()
    bound = []
    mode = "request" if outcome in {"request", "recorded"} else "prepare"
    audit = "b" * 64
    marker = "release-" + "c" * 32

    def recover(module, version, run_id, attempt, receipt_sha, audit_sha):
        bound.append(module)
        assert (version, run_id, attempt, receipt_sha, audit_sha) == (
            "0.9.49", 123, 1, "a" * 64, audit if mode == "request" else None,
        )
        assert module.paths()[1] == tail and module.TAIL_LOCK[0] == version
        if outcome == "capacity-refusal":
            raise InvalidCapacity("Mac job executed")
        if outcome == "unavailable":
            raise OSError("private provider detail")
        return {"audit_sha256": audit, "replacement_marker": marker if mode == "request" else None,
                "head": "d" * 40, "mac_job": 456, "linux_artifact": 789, "request_recorded": outcome == "recorded"}

    monkeypatch.setattr(acceptance_capacity, "recover", recover)
    args = capacity_args("0.9.49", mode, *(["--audit-sha256", audit] if mode == "request" else []))
    out = invoke(rt, args)
    if outcome == "prepare":
        assert out.exit_code == 0 and f"Prepared capacity audit {audit}" in out.stdout
        assert "Mac job 456" in out.stdout and "Linux receipt 789" in out.stdout
    elif outcome == "request":
        assert out.exit_code == 0 and marker in out.stdout and "Original rejection 123 preserved" in out.stdout
    elif outcome == "recorded":
        assert out.exit_code == 0 and "already recorded" in out.stdout and "No dispatch repeated" in out.stdout
    elif outcome == "capacity-refusal":
        assert out.exit_code == 1 and "Mac job executed" in out.stderr
    else:
        assert out.exit_code == 1 and "evidence could not be authenticated" in out.stderr
        assert "private provider detail" not in out.stderr
    assert len(bound) == 1 and bound[0].TAIL_LOCK is None and bound[0].RECEIPT_OVERRIDE is None
    assert tail.read_bytes() == before and gh.calls == []


def test_capacity_cli_missing_receipt_and_lock_contention_refuse_before_remote_access(tmp_path, monkeypatch):
    import fcntl

    gh = FakeGh()
    rt = make(tmp_path, monkeypatch, gh)
    absent = invoke(rt, capacity_args())
    assert absent.exit_code == 1 and "tail receipt is absent" in absent.stderr
    tail = statedir.root() / "release/v0.9.49.json"
    tail.parent.mkdir(parents=True, exist_ok=True)
    tail.write_text('{"accepted": false}')
    with tail.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = invoke(rt, capacity_args())
    assert busy.exit_code == 1 and "tail of v0.9.49 is running" in busy.stderr
    assert gh.calls == []


def pypi(monkeypatch, rules: dict):
    class Reply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            return b"{}"

    def urlopen(request, timeout=None, **kwargs):
        url = request if isinstance(request, str) else request.full_url
        status = next((code for part, code in rules.items() if part in url), 404)
        if status != 200:
            raise urllib.error.HTTPError(url, status, "scripted", {}, None)
        return Reply()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def files(cache: Path) -> dict:
    out = {}
    for path in sorted(p for p in cache.rglob("*") if p.is_file()):
        name, text = str(path.relative_to(cache)), path.read_text()
        try:
            out[name] = json.loads(text) if name.endswith(".json") else text
        except ValueError:
            out[name] = text
    return out


def renamed(state: dict) -> dict:
    """A recorded state (paths in ~/.cache, old names) as the state directory holds it: the old prefix goes."""
    return {path.removeprefix("hz-"): content for path, content in state.items()}


def timeless(value):
    """The same data without its moments in time (receipt stamps, the archive's file name)."""
    if isinstance(value, dict):
        return {STAMP.sub("TIME", key): timeless(item) for key, item in value.items()}
    if isinstance(value, list):
        return [timeless(item) for item in value]
    return STAMP.sub("TIME", value) if isinstance(value, str) else value


@pytest.mark.parametrize("name", sorted(NATIVE))
def test_native_does_what_the_old_step_runner_did(name, tmp_path, monkeypatch):
    old = json.loads((TRANSCRIPTS / f"{name}.json").read_text())
    gh = FakeGh()
    for needle, answer in old["gh_rules"].items():
        gh.on(needle, *(answer[SEQ] if isinstance(answer, dict) and SEQ in answer else [answer]))
    rt = make(tmp_path, monkeypatch, gh)
    cache = statedir.root()  # the transcripts were recorded in ~/.cache under the old names: the same files, new names
    for path, content in renamed(old["state_before"]).items():
        (cache / path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        (cache / path).write_text(content if isinstance(content, str) else json.dumps(content))
    pypi(monkeypatch, old["pypi"])
    # The cut before the freeze (release branch, scope, notes audit) is newer than the old step runner and needs a release
    # checkout (test_native_release_audit_before_freeze.py); the replayed scenarios start past it.
    fresh = area.runner

    def runner():
        module = fresh()
        module.precut_release_pr = lambda *_: None
        return module

    monkeypatch.setattr(area, "runner", runner)

    out = invoke(rt, ["--format", "json", *NATIVE[name]])
    doc = json.loads(out.stdout.replace(str(cache) + "/", "~/.cache/hz-"))  # the recorded lines name the old paths

    if name == "drop-close-pr":  # the legacy response lacked the ownership and head proof needed for conditional deletion
        assert out.exit_code == doc["exit"] == 1 and "cannot prove release PR repository ownership" in doc["stopped"]
        [read] = gh.lines()
        assert read.startswith("api graphql") and "headRefOid" in read and "updateRefs(" not in read
        unchanged = renamed(old["state_before"])
        assert all(files(cache)[path] == data for path, data in unchanged.items())
        assert not (cache / "release-dropped").exists()
        return
    assert out.exit_code == old["exit"] == doc["exit"], out
    # The price read before a first cut is newer than the old step runner (test_native_release_auto_retry.py).
    calls = [call for call in gh.calls if not any("_priced_model.py" in part for part in call)]
    assert [call[1:] for call in calls] == old["gh_calls"] and all(call[0] == "gh" for call in calls)  # the same reads and writes, in the same order
    was_stopped = next((line.removeprefix("STOPPED: ") for line in old["stderr"] if line.startswith("STOPPED: ")), "")
    assert timeless(doc["lines"]) == timeless([translate(line) for line in old["stdout"] + [e for e in old["stderr"] if not e.startswith("STOPPED: ")]])
    assert doc["stopped"] == translate(was_stopped)
    assert timeless(files(cache)) == timeless(renamed(old["state_after"]))  # receipts, holds, locks, the freeze file, the archive: byte-equal data
    progress = [line for line in out.stderr.replace(str(cache) + "/", "~/.cache/hz-").splitlines()]
    assert timeless(progress) == timeless([translate(line) for line in old["stdout"]])  # every step is shown as it happens
    assert "hz-" not in out.stdout.replace(".cache/hz-release", "") and "hz-" not in "".join(doc["lines"]).replace(".cache/hz-release", "")


def test_the_transcripts_cover_a_freeze_a_receipt_and_two_github_writes():
    seen = {name: json.loads((TRANSCRIPTS / f"{name}.json").read_text()) for name in NATIVE}
    assert "hz-merge-freeze" in seen["resume-main-red"]["state_after"] and seen["resume-main-red"]["state_after"]["hz-release.json"] == {"version": "0.9.41"}
    assert seen["absorb"]["state_after"]["hz-release/v0.9.40.json"]["absorbed_by"] == "0.9.41"
    writes = [" ".join(call[:4]) for call in seen["drop-close-pr"]["gh_calls"] if call[0] == "pr" or "--method" in call]
    assert writes == ["pr close 812 -R", "api --method DELETE repos/helmut-hoffer-von-ankershoffen/heinzel/git/refs/heads/release/v0.9.41"]
    assert "hz-release-holds/" + "c" * 32 in seen["drop-close-pr"]["state_after"] and "hz-release-holds/" + "b" * 32 not in seen["drop-close-pr"]["state_after"]


# ----------------------------------------------------------------------------- the commands themselves
def test_the_release_writers_reach_the_command_module_the_release_library_and_the_queue_library():
    from steuermaschine.reviewgraph import reach
    from steuermaschine_heinzel import native

    found = reach(c for c in native.commands() if getattr(c, "path", "").startswith(("release resume", "release drop", "release plugin")))
    assert len(found) >= 3
    for unit in found:
        names = {name.removeprefix("steuermaschine_heinzel/native/") for name in unit.files}
        assert {"release.py", "release_lib/runner.py", "release_lib/candidate_policy.py", "queue_lib/core_policy.py", "release_lib/moved_map.py", "queue_lib/hzlib.py",
                "queue_lib/merge_train.py", "queue_lib/release_candidate.py"} <= names, unit.path
        assert not any(name.startswith("release_read") for name in names), unit.path


def test_the_policy_reader_reaches_every_release_writer_and_no_copy_of_core_is_kept():
    """The pins are Core's reviewed release policy at the checked commit: the plugin keeps no copy of Core's files, and
    a change to the reader of that policy (queue_lib/core_policy.py) reaches every release write command."""
    from steuermaschine.reviewgraph import reach, reached_by
    from steuermaschine_heinzel import native
    from steuermaschine_heinzel.native.queue_lib import core_policy

    lib = Path(core_policy.__file__).resolve().parent.parent / "release_lib"
    assert not (lib / "approved_sources").exists() and not (lib / "approved.py").exists()
    wanted = {"release resume", "release plugin", "release drop"}  # not the admission route (release admit ...): its own unit
    found = reach(c for c in native.commands() if getattr(c, "writes", False) and c.path in wanted)
    assert {unit.path for unit in found} == wanted
    reader = "plugins/heinzel/src/steuermaschine_heinzel/native/queue_lib/core_policy.py"
    assert set(reached_by(found, [reader])) == wanted


def typed(rt, monkeypatch, *args):
    seen = []
    monkeypatch.setattr(area, "run", lambda module, argv, **kwargs: seen.append(argv) or (0, [], []))
    out = invoke(rt, ["--format", "json", "release", *args])
    assert out.exit_code == 0, out
    return seen[0], json.loads(out.stdout)


def test_every_typed_option_becomes_the_step_runners_argument(tmp_path, monkeypatch):
    rt = make(tmp_path, monkeypatch, FakeGh())
    argv, doc = typed(rt, monkeypatch, "resume", "0.9.41", "--intro", "Faster start", "--snapshot-acceptance", "--candidate-gate", "--timeout", "90", "--wait-previous", "30")
    assert argv == ["0.9.41", "--snapshot-acceptance", "--candidate-gate", "--intro", "Faster start", "--timeout", "90", "--wait-previous", "30"] and doc["action"] == "resume"
    assert typed(rt, monkeypatch, "resume", "patch")[0] == ["patch"]  # nothing is added that was not typed
    assert typed(rt, monkeypatch, "resume", "0.9.41", "--pause") == (["0.9.41", "--pause"], doc | {"action": "pause"})
    assert typed(rt, monkeypatch, "resume", "0.9.41", "--prepare-only")[1]["action"] == "prepare-only"
    assert typed(rt, monkeypatch, "resume", "0.9.41", "--refresh")[0] == ["0.9.41", "--refresh"]
    assert typed(rt, monkeypatch, "resume", "0.9.41", "--recut", "--reason", "candidate red, fixed by #1013")[0] == [
        "0.9.41", "--recut", "--reason", "candidate red, fixed by #1013"]
    assert typed(rt, monkeypatch, "resume", "0.9.41", "--withdraw", "--reason", "the owner holds this release") == (
        ["0.9.41", "--withdraw", "--reason", "the owner holds this release"], doc | {"action": "withdraw"})
    assert typed(rt, monkeypatch, "resume", "migrate-legacy")[1]["action"] == "migrate-legacy"
    assert typed(rt, monkeypatch, "resume", "0.9.40", "--absorb", "--reason", "review: infra only")[0] == ["--absorb", "0.9.40", "--reason", "review: infra only"]
    assert typed(rt, monkeypatch, "resume", "0.9.41", "--acceptance-ref", "main", "--replace-acceptance-run", "77", "--replace-reason", "runner died")[0] == [
        "0.9.41", "--acceptance-ref", "main", "--replace-acceptance-run", "77", "--replace-reason", "runner died"]
    assert typed(rt, monkeypatch, "resume", "0.9.41", "--waive-job", "Coverage=abc", "--owner-quote", "waive coverage once")[0] == [
        "0.9.41", "--waive-job", "Coverage=abc", "--owner-quote", "waive coverage once"]
    assert typed(rt, monkeypatch, "resume", "0.9.41", "--use-candidate-composite", "88")[0] == ["0.9.41", "--use-candidate-composite", "88"]
    argv, doc = typed(rt, monkeypatch, "resume", "0.9.41", "--candidate-capacity", "request", "--candidate-run", "5", "--expected-audit-sha256", "a", "--expected-receipt-sha256", "b",
                      "--expected-freeze-token", "c")
    assert argv == ["0.9.41", "--candidate-capacity", "request", "--candidate-run", "5", "--expected-audit-sha256", "a", "--expected-receipt-sha256", "b",
                    "--expected-freeze-token", "c"] and doc["action"] == "candidate-capacity"
    argv, doc = typed(rt, monkeypatch, "resume", "0.9.41", "--reject-release", "--failed-compose-run", "9", "--failed-compose-attempt", "1", "--expected-receipt-sha256", "b",
                      "--expected-freeze-token", "c", "--expected-compose-head", "d", "--expected-core-source", "e", "--reason", "compose failed")
    assert argv == ["0.9.41", "--reject-release", "--reason", "compose failed", "--expected-receipt-sha256", "b", "--expected-freeze-token", "c", "--failed-compose-run", "9",
                    "--failed-compose-attempt", "1", "--expected-compose-head", "d", "--expected-core-source", "e"] and doc["action"] == "reject"
    assert typed(rt, monkeypatch, "plugin", "audio", "--timeout", "5") == (["--plugin", "audio", "--timeout", "5"], doc | {"action": "plugin", "version": ""})
    assert typed(rt, monkeypatch, "drop", "0.9.41", "--reason", "red", "--close-pr")[0] == ["0.9.41", "--drop-candidate", "--reason", "red", "--close-pr"]
    sha = "b" * 40
    args = ["drop", "0.9.41", "--reason", "red", "--close-pr", "--adopt-pr", "820", "--adopt-head", sha]
    assert typed(rt, monkeypatch, *args)[0] == ["0.9.41", "--drop-candidate", *args[2:]]
    bound = ["drop", "0.9.41", "--reason", "red", "--close-pr", "--bind-owned-candidate", f"820,{sha},{sha},{sha},{'d' * 32}"]
    assert typed(rt, monkeypatch, *bound)[0] == ["0.9.41", "--drop-candidate", *bound[2:]]


def test_adopt_refuses_an_existing_native_cut_receipt(tmp_path, monkeypatch):
    gh = FakeGh()
    rt = make(tmp_path, monkeypatch, gh)
    rt.providers.store.save(area.CUT_KIND, "0.9.41", {"version": "0.9.41"})
    out = invoke(rt, ["release", "drop", "0.9.41", "--reason", "candidate failed", "--close-pr", "--adopt-pr", "820", "--adopt-head", "b" * 40])
    assert out.exit_code != 0 and "release cut state exists" in out.stderr and gh.calls == []


def test_a_combination_the_step_runner_refuses_is_a_refusal_with_exit_2_and_nothing_written(tmp_path, monkeypatch):
    gh = FakeGh()
    rt = make(tmp_path, monkeypatch, gh)
    for args, why in ((["resume", "patch", "--pause"], "--pause requires an exact core version"), (["resume", "0.9.41", "--absorb"], "--absorb needs --reason"),
                      (["resume", "0.9.41", "--replace-reason", "x"], "--replace-reason requires --replace-acceptance-run"),
                      (["resume", "0.9.41", "--candidate-run", "5"], "candidate audit identity requires --candidate-capacity"),
                      (["drop", "patch", "--reason", "x"], "needs an exact core version X.Y.Z")):
        out = invoke(rt, ["release", *args])
        assert out.exit_code == 2 and why in out.stderr, (args, out)
    assert gh.calls == [] and list((tmp_path / ".cache").iterdir()) == []


def test_resume_of_a_real_finished_tail_stops_before_any_github_call_when_another_command_holds_its_lock(tmp_path, monkeypatch):
    import fcntl

    gh = FakeGh()
    rt = make(tmp_path, monkeypatch, gh)
    shutil.copytree(REAL / "tails", statedir.root() / "release")
    before = (statedir.root() / "release/v0.9.39.json").read_bytes()
    with (statedir.root() / "release/v0.9.39.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = invoke(rt, ["release", "resume", "0.9.39", "--snapshot-acceptance"])
    assert out.exit_code == 1 and out.stdout.strip().startswith("STOPPED: tail of v0.9.39 is running. Run the same command again")
    assert gh.calls == [] and (statedir.root() / "release/v0.9.39.json").read_bytes() == before
    out = invoke(rt, ["--format", "json", "release", "resume", "0.9.39", "--absorb", "--reason", "fixed in 0.9.40 by #800"])
    doc = area.ReleaseRun.model_validate(json.loads(out.stdout))  # the real receipt of an ACCEPTED release: nothing to absorb
    assert doc.exit == 1 and doc.stopped.startswith("release 0.9.39 is ACCEPTED: nothing to absorb") and doc.stands == "tail" and doc.finished and doc.accepted is True
    assert doc.acceptance_run == 43158281029 and (statedir.root() / "release/v0.9.39.json").read_bytes() == before


def test_drop_of_the_real_pretag_receipt_in_text_and_json(tmp_path, monkeypatch):
    def scripted():
        gh = FakeGh()
        gh.on("api graphql", {"data": {"repository": {"ref": None, "branch": None, "release": None, "pullRequests": {"nodes": []}}}})
        gh.on("actions/runs?branch=release/v0.9.40", {"total_count": 0, "workflow_runs": []})
        return gh

    receipt = json.loads((REAL / "receipt-0.9.40-pretag.json").read_text())
    for form in ("text", "json"):
        home = tmp_path / form
        home.mkdir()
        gh = scripted()
        rt = make(home, monkeypatch, gh)
        pypi(monkeypatch, {})
        shutil.copy(REAL / "receipt-0.9.40-pretag.json", statedir.root() / "release.json")
        (statedir.root() / "release-holds").mkdir(mode=0o700)
        (statedir.root() / "release-holds" / receipt["freeze_token"]).write_text("0.9.40")
        (statedir.root() / "merge-freeze").touch()  # an incident hold: never touched
        out = invoke(rt, ["--format", form, "release", "drop", "0.9.40", "--reason", "candidate red twice; cut again after the fix"])
        assert out.exit_code == 0, out
        archived = list((statedir.root() / "release-dropped").glob("v0.9.40-*.json"))
        assert len(archived) == 1 and not (statedir.root() / "release.json").exists() and list((statedir.root() / "release-holds").iterdir()) == []
        assert (statedir.root() / "merge-freeze").exists() and gh.writes() == []
        kept = json.loads(archived[0].read_text())
        assert kept["version"] == "0.9.40" and kept["freeze_token"] == receipt["freeze_token"] and kept["drop"]["reason"].startswith("candidate red twice")
        if form == "json":
            doc = area.ReleaseDrop.model_validate(json.loads(out.stdout))
            assert doc.dropped and doc.hold == "owned" and doc.archive == str(archived[0]) and doc.other_holds_remain and not doc.branch_deleted and doc.closed_pull_requests == []
        else:
            lines = out.stdout.splitlines()
            assert lines[0].startswith("DROPPED 0.9.40: its owned hold was removed; receipt archived at ") and lines[0].endswith("A fresh `sm release resume 0.9.40` starts clean.")
            assert lines[1].startswith("note: other merge holds remain")


def test_a_drop_archives_the_cut_state_so_a_later_cut_starts_fresh(tmp_path, monkeypatch):
    gh = FakeGh()
    gh.on("api graphql", {"data": {"repository": {"ref": None, "branch": None, "release": None, "pullRequests": {"nodes": []}}}})
    gh.on("actions/runs?branch=release/v0.9.40", {"total_count": 0, "workflow_runs": []})
    rt = make(tmp_path, monkeypatch, gh)
    pypi(monkeypatch, {})
    receipt = json.loads((REAL / "receipt-0.9.40-pretag.json").read_text())
    shutil.copy(REAL / "receipt-0.9.40-pretag.json", statedir.root() / "release.json")
    (statedir.root() / "release-holds").mkdir(mode=0o700)
    (statedir.root() / "release-holds" / receipt["freeze_token"]).write_text("0.9.40")
    cut = {"key": "0.9.40", "steps": {"admit prepare": {"status": "done", "detail": "prepared 71d394adb248"}}, "inputs": {"packet": "/p/packet.json"}}
    rt.providers.store.save(area.CUT_KIND, "0.9.40", cut)
    rt.providers.store.save(area.CUT_KIND, "0.9.41", {"key": "0.9.41"})  # another version's cut: untouched
    out = invoke(rt, ["--format", "json", "release", "drop", "0.9.40", "--reason", "candidate red twice; cut again after the fix"])
    assert out.exit_code == 0, out
    doc = area.ReleaseDrop.model_validate(json.loads(out.stdout))
    assert rt.providers.store.load(area.CUT_KIND, "0.9.40") is None and rt.providers.store.load(area.CUT_KIND, "0.9.41") == {"key": "0.9.41"}
    key = doc.cut_state_archived.removeprefix(area.CUT_ARCHIVE_KIND + "/")
    assert doc.cut_state_archived.startswith(area.CUT_ARCHIVE_KIND + "/0.9.40-") and rt.providers.store.load(area.CUT_ARCHIVE_KIND, key) == cut
    assert any("a later cut starts fresh" in line for line in doc.lines)


@pytest.mark.parametrize(("change", "expected"), [
    ({}, ""),
    ({"merge_route": "unknown"}, "steps after the tag"),
    ({"pypi": "published"}, "steps after the tag"),
    ({"freeze_token": "bad"}, "valid owned hold token"),
    ({"release_pr_opened": {"pr": 959, "head": "c" * 40, "at": "2026-11-24T01:00:00Z"}}, "not the exact eligible release PR"),
])
def test_drop_accepts_only_the_exact_reviewed_pretag_receipt(tmp_path, monkeypatch, change, expected):
    version, head, token = "0.9.55", "02a1b4e9a07e7883a4cef9a8bb490588543d70d2", "b" * 32
    name = f"release/v{version}"
    pr = {"number": 959, "headRefName": name, "isCrossRepository": False, "headRefOid": head,
          "baseRefName": "main", "autoMergeRequest": None}
    branch = {"name": name, "target": {"oid": head}}

    def github(state, ref):
        return {"data": {"repository": {"id": "fixture-repository", "ref": None, "branch": ref, "release": None,
                                         "pullRequests": {"nodes": [pr | {"state": state}]}}}}

    gh = FakeGh().on("api graphql", github("OPEN", branch), github("CLOSED", None))
    gh.on(f"actions/runs?branch={name}", {"total_count": 0, "workflow_runs": []})
    gh.on("name:$ref,beforeOid:$before", {"data": {"updateRefs": {"clientMutationId": None}}})
    rt = make(tmp_path, monkeypatch, gh)
    pypi(monkeypatch, {})
    receipt = {"version": version, "freeze_token": token, "merge_route": "reviewed-release-queue",
               "release_pr_opened": {"pr": 959, "head": head, "at": "2026-11-24T01:00:00Z"}} | change
    path = statedir.root() / "release.json"
    path.write_text(json.dumps(receipt))
    hold = statedir.root() / "release-holds" / token
    hold.parent.mkdir(mode=0o700)
    hold.write_text(version)
    out = invoke(rt, ["release", "drop", version, "--reason", "candidate proof failed on the shelf", "--close-pr"])
    if expected:
        assert out.exit_code == 1 and expected in out.stdout
        assert not gh.writes() and not any("updateRefs(" in call for call in gh.lines())
        assert hold.exists() and json.loads(path.read_text()) == receipt
    else:
        assert out.exit_code == 0 and "--snapshot-acceptance --reviewed-queue" in out.stdout
        assert not hold.exists() and not path.exists()
        [archived] = (statedir.root() / "release-dropped").glob(f"v{version}-*.json")
        assert json.loads(archived.read_text())["release_pr_opened"] == receipt["release_pr_opened"]
        assert len([call for call in gh.lines() if "api graphql" in call and "headRefOid" in call]) == 2
        [mutation] = [call for call in gh.lines() if "updateRefs(" in call]
        assert f"before={head}" in mutation and f"ref=refs/heads/{name}" in mutation and "force:false" in mutation
        assert not gh.writes()


def test_a_refused_drop_leaves_the_cut_state_alone(tmp_path, monkeypatch):
    rt = make(tmp_path, monkeypatch, FakeGh())
    rt.providers.store.save(area.CUT_KIND, "0.9.40", {"key": "0.9.40"})
    out = invoke(rt, ["release", "drop", "0.9.40", "--reason", "candidate red twice; cut again after the fix"])
    assert out.exit_code != 0 and rt.providers.store.load(area.CUT_KIND, "0.9.40") == {"key": "0.9.40"}


def test_a_resume_is_refused_while_a_drop_is_recorded_but_unfinished(tmp_path, monkeypatch):
    rt = make(tmp_path, monkeypatch, FakeGh())
    (statedir.root() / "release.json").write_text(json.dumps({"version": "0.9.41", "freeze_token": "b" * 32, "drop": {"version": "0.9.41"}}))
    out = invoke(rt, ["release", "resume", "0.9.41"])
    assert out.exit_code == 1 and "a drop of 0.9.41 is recorded but unfinished; finish it first with `sm release drop 0.9.41 --reason ...`" in out.stdout


def test_the_steps_exposed_for_a_pipeline_are_the_runners_steps_in_its_order(tmp_path, monkeypatch):
    import inspect

    from steuermaschine.native import NativeRuntime, using

    rt = make(tmp_path, monkeypatch, FakeGh())
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        module = area.runner()
    assert module.hzlib.sleep == rt.providers.clock.sleep  # a pipeline's waits sleep on the clock provider too
    for _name, done, act in area.CUT_STEPS:
        assert all(callable(getattr(module, function)) for function in (*done, *act)), _name
    core = inspect.getsource(module.freeze_to_release_pr) + inspect.getsource(module.release_core)  # in the runner's order
    places = [core.index(marker) for marker in ('step("freeze"', 'step("main gate (train path)"', 'step("main tip green"', 'step("release PR open"',
                                                'step("previous release accepted"', 'step("release PR merged"', 'step("tag"', "lift_freeze_at_tag(", 'step("release published"',
                                                "pypi_step(", "compose_step(", "acceptance_step(", "verdict(run_id)")]
    assert places == sorted(places) and len(places) == len(area.CUT_STEPS)
    for function in ("acquire_global_lock", "route_to_tail", "free_global_lock", "free_tail_lock", "tail_receipt", "state", "remember"):
        assert callable(getattr(module, function))


def test_live_runs_the_mini_update_only_after_accepted_and_exits_on_its_proof(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native import mini

    rt = make(tmp_path, monkeypatch, FakeGh().on("api repos/", 404))
    asked = []

    def proof(w, minimum=None):
        asked.append(minimum)
        return mini.MiniVerify(live=minimum == "0.9.41", version=minimum or "", reason="installed v0.9.40 does not satisfy minimum", updated=["kickstarted web"])
    monkeypatch.setattr(mini, "update", proof)
    from steuermaschine_heinzel.native import release_ios

    tested = []
    monkeypatch.setattr(release_ios, "stage", lambda w, version: tested.append(version) or [f"IOS NOT-CLEAN {version}: testflight upload exited 70"])
    receipt: dict = {}
    monkeypatch.setattr(area, "receipt_of", lambda module, version: ("tail", receipt))
    monkeypatch.setattr(area, "run", lambda module, argv, **kwargs: (0, ["ACCEPTED 0.9.41 (run 7)"], []))
    receipt.update(version="0.9.41", finished=True, accepted=True, acceptance_run=7)
    out = invoke(rt, ["release", "resume", "0.9.41", "--live"])
    # A TestFlight failure is reported beside LIVE-OK and leaves the exit code alone (its alarm is the signal).
    assert out.exit_code == 0 and out.stdout.splitlines() == ["ACCEPTED 0.9.41 (run 7)", "update: kickstarted web", "plugins: ", "LIVE-OK 0.9.41",
                                                              "IOS NOT-CLEAN 0.9.41: testflight upload exited 70"] and asked == ["0.9.41"] == tested
    monkeypatch.setattr(mini, "update", lambda w, minimum=None: mini.MiniVerify(reason="the version served on port 8737 is 0.9.40, the installed one 0.9.41"))
    out = invoke(rt, ["release", "resume", "0.9.41", "--live"])
    assert out.exit_code == 1 and out.stdout.splitlines()[-2] == "NOT-LIVE: the version served on port 8737 is 0.9.40, the installed one 0.9.41"
    assert tested == ["0.9.41", "0.9.41"]  # iOS publishing does not depend on the Mini: it runs at NOT-LIVE too
    receipt.update(accepted=False)  # NOT ACCEPTED, unfinished or stopped: the Mini is never touched
    monkeypatch.setattr(area, "run", lambda module, argv, **kwargs: (1, ["NOT ACCEPTED 0.9.41 (run 7)"], []))
    monkeypatch.setattr(mini, "update", lambda *a, **k: pytest.fail("the Mini was touched"))
    monkeypatch.setattr(release_ios, "stage", lambda *a, **k: pytest.fail("TestFlight was touched"))
    assert invoke(rt, ["release", "resume", "0.9.41", "--live"]).exit_code == 1
    assert invoke(rt, ["release", "resume", "patch", "--live"]).exit_code == 2
    assert invoke(rt, ["release", "resume", "0.9.41", "--pause", "--live"]).exit_code == 2


def test_release_resume_refuses_an_unset_records_checkout_before_its_first_step(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import wire

    gh = FakeGh()
    make(tmp_path, monkeypatch, gh)
    monkeypatch.delenv("SM_HEINZEL__QUEUE_RECORDS_DIR", raising=False)
    conf = {"release_dir": str(tmp_path / "work"), "release_core_checkout": str(tmp_path / "core")}
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": conf}, Path("."))
    rt = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings, _providers=fake_providers(commands=gh))
    seen = []
    monkeypatch.setattr(area, "run", lambda module, argv, **kwargs: seen.append(argv) or (0, [], []))
    saved = list(wire._records)
    try:
        out = invoke(rt, ["release", "resume", "0.9.41"])
        assert out.exit_code != 0 and "queue_records_dir" in out.stderr, out
        assert seen == [] and gh.writes() == []
        assert invoke(rt, ["release", "resume", "0.9.41", "--pause"]).exit_code == 0  # a pause never reads the records
        assert seen == [["0.9.41", "--pause"]]
    finally:
        wire._records[:] = saved


def test_the_ios_stage_starts_at_publish_beside_the_tail_and_neither_waits_for_the_other(tmp_path, monkeypatch):
    """Owner decision 2026-12-14: the internal TestFlight build starts when the signed release is published, beside PyPI,
    compose and acceptance. v0.9.90 waited 38.5 minutes for acceptance and the Mini before its iOS step began."""
    import threading

    from steuermaschine_heinzel.native import mini, release_ios

    rt = make(tmp_path, monkeypatch, FakeGh().on("api repos/", 404))
    order: list[str] = []
    began, go = threading.Event(), threading.Event()

    def testflight(w, version, gate, proven):
        assert proven == ""  # the driver's own release on main: uploaded at the tag as before
        began.set()
        assert gate(30) == ""  # the runner said the release is published: the build may be confirmed
        assert go.wait(10)  # still building while the tail and the Mini update finish
        order.append(f"ios {version}")
        return [f"IOS NOT-CLEAN {version}: testflight upload exited 70"]

    def tail(code, last):
        def run(module, argv, **kwargs):
            assert argv[0] == "0.9.41"
            module.at_published("0.9.41")  # what the runner does after its step `release published`
            if module.AT_PUBLISHED is not None:
                assert began.wait(10)  # the build has started before PyPI, compose and acceptance
            order.append("verdict")
            if code:  # no Mini update follows: the build may end now, after the verdict
                go.set()
            return code, [last], []
        return run

    def proof(w, minimum=None):
        order.append("mini")
        go.set()
        return mini.MiniVerify(live=True, version=minimum or "")
    monkeypatch.setattr(release_ios, "stage", testflight)
    monkeypatch.setattr(mini, "update", proof)
    receipt = dict(version="0.9.41", finished=True, accepted=True, acceptance_run=7)
    monkeypatch.setattr(area, "receipt_of", lambda module, version: ("tail", receipt))
    monkeypatch.setattr(area, "run", tail(0, "ACCEPTED 0.9.41 (run 7)"))
    out = invoke(rt, ["release", "resume", "0.9.41", "--live"])
    # A NOT-CLEAN build held neither the verdict nor the Mini update, and leaves the exit code alone; it ran once.
    assert out.exit_code == 0 and out.stdout.splitlines()[-2:] == ["LIVE-OK 0.9.41", "IOS NOT-CLEAN 0.9.41: testflight upload exited 70"]
    assert order == ["verdict", "mini", "ios 0.9.41"]
    # NOT ACCEPTED: the build that started at publish is still reported (an alarm, never an un-publish); the Mini is not touched.
    order.clear()
    began.clear()
    go.clear()
    receipt.update(accepted=False)
    monkeypatch.setattr(mini, "update", lambda *a, **k: pytest.fail("the Mini was touched"))
    monkeypatch.setattr(area, "run", tail(1, "NOT ACCEPTED 0.9.41 (run 7)"))
    out = invoke(rt, ["release", "resume", "0.9.41", "--live"])
    assert out.exit_code == 1 and out.stdout.splitlines() == ["NOT ACCEPTED 0.9.41 (run 7)", "IOS NOT-CLEAN 0.9.41: testflight upload exited 70"]
    assert order == ["verdict", "ios 0.9.41"]
    # Without --live a plain resume starts no build; `sm release VERSION` (the driver) does, through IOS_AT_PUBLISH.
    order.clear()
    began.clear()
    go.clear()
    monkeypatch.setattr(release_ios, "stage", lambda *a, **k: pytest.fail("TestFlight was touched"))
    assert invoke(rt, ["release", "resume", "0.9.41"]).exit_code == 1 and order == ["verdict"]
    monkeypatch.setattr(release_ios, "stage", testflight)
    order.clear()
    go.clear()
    token = area.IOS_AT_PUBLISH.set(True)
    try:
        assert invoke(rt, ["release", "resume", "0.9.41"]).stdout.splitlines()[-1].startswith("IOS NOT-CLEAN 0.9.41") and order == ["verdict", "ios 0.9.41"]
    finally:
        area.IOS_AT_PUBLISH.reset(token)


def test_the_runner_calls_the_publish_hook_right_after_the_release_is_published_on_both_paths(tmp_path, monkeypatch):
    import inspect

    from steuermaschine.native import NativeRuntime, using

    rt = make(tmp_path, monkeypatch, FakeGh())
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        module = area.runner()
    source = inspect.getsource(module)
    step = '    step("release published", lambda: release_published(tag), None, timeout, {})\n'
    # The release-PR path also stops at a failed Publish; the tag-on-main path only approves the signing run.
    published = (step.format("publish_watch(tag)"), step.format("lambda: approve_signing(tag)"))
    # Both release paths: straight after the publish step (and the release candidate's pre-release check, a no-op for a
    # final), before the hosted tail is followed or PyPI is dispatched.
    checked = "    require_rc_prerelease(version)\n"
    for line in published:
        assert source.count(line) == 1 == source.count(line + checked + "    at_published(version)\n    if hosted_tail_owns(tag):")
    seen: list[str] = []
    receipt: dict = {}
    module.state = lambda: receipt
    module.at_published("0.9.41")  # no hook set: nothing happens
    module.AT_PUBLISHED = seen.append
    module.at_published("0.9.41")  # the verdict is open: the build starts beside the tail
    receipt.update(version="0.9.41", finished=True, accepted=True)
    module.at_published("0.9.41")  # a resume of an accepted release: the step runs again and only verifies its build
    assert seen == ["0.9.41", "0.9.41"]
    # A resume of a release already NOT ACCEPTED (or absorbed) must never upload its first build.
    for verdict in ({"accepted": False}, {"accepted": False, "absorbed_by": "0.9.42"}, {"accepted": None}):
        receipt.update(finished=True, **verdict)
        module.at_published("0.9.41")
    assert seen == ["0.9.41", "0.9.41"]


def test_patch_starts_the_ios_stage_at_publish_and_an_error_while_it_runs_is_said_not_silent(tmp_path, monkeypatch):
    import threading

    from steuermaschine_heinzel.native import release_ios

    rt = make(tmp_path, monkeypatch, FakeGh())
    began, go, built = threading.Event(), threading.Event(), []

    def testflight(w, version, gate, proven):
        assert proven == ""  # the driver's own release on main: uploaded at the tag as before
        began.set()
        assert go.wait(10)
        built.append(version)
        return [f"IOS-OK {version} build 7"]

    def tail(module, argv, **kwargs):
        assert argv[0] == "patch"
        module.at_published("0.9.42")  # the runner resolved `patch` to the version it publishes
        assert began.wait(10)
        go.set()
        return 1, ["release v0.9.42"], ["STOPPED: acceptance: timed out"]
    monkeypatch.setattr(release_ios, "stage", testflight)
    monkeypatch.setattr(area, "receipt_of", lambda module, version: ("tail", {"version": version}))
    monkeypatch.setattr(area, "run", tail)
    token = area.IOS_AT_PUBLISH.set(True)  # as `sm release patch` (the driver) sets it
    try:
        out = invoke(rt, ["release", "resume", "patch"])
        assert out.exit_code == 1 and out.stdout.splitlines() == ["STOPPED: acceptance: timed out", "IOS-OK 0.9.42 build 7"] and built == ["0.9.42"]
        # The tail raises while the build still runs: the error stands, and one line says what the process now waits for.
        began.clear()
        go.clear()
        said: list[str] = []
        tell = area.tell_ios_runs

        def telling(testflight):
            said.append(testflight.still_running())
            tell(testflight)  # the real one: saying it never replaces the error
            go.set()

        def broken(module, argv, **kwargs):
            module.at_published("0.9.42")
            assert began.wait(10)
            raise RuntimeError("GitHub answered nonsense")
        monkeypatch.setattr(area, "tell_ios_runs", telling)
        monkeypatch.setattr(area, "run", broken)
        with pytest.raises(RuntimeError, match="GitHub answered nonsense"):
            invoke(rt, ["release", "resume", "patch"])
        assert said == ["ios: the TestFlight step of v0.9.42 is still running and this command waits for it; "
                        "its receipt ios/v0.9.42.json holds the result (sm release status)"]
    finally:
        go.set()
        area.IOS_AT_PUBLISH.reset(token)


def test_the_runner_calls_the_tag_hook_once_the_tag_exists_on_both_paths(tmp_path, monkeypatch):
    """zh04n: the TestFlight archive starts at the tag (0.9.95: 9m22 of signing and publishing before the old start)."""
    import inspect

    from steuermaschine.native import NativeRuntime, using

    rt = make(tmp_path, monkeypatch, FakeGh())
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        module = area.runner()
    source = inspect.getsource(module)
    # release_core: after the tag step of both the plain and the exact-queue branch, before the freeze lifts and the publish.
    assert source.count('        step("tag", lambda: has_tag(CORE, tag), None, timeout, tag_watch(tag))\n    at_tagged(version)\n    lift_freeze_at_tag(') == 1
    exact = source[source.index("def exact_queue_release("):]
    assert 'step("tag", hosted_tag_ready, None, timeout, tag_watch(tag, candidate.pr))' in exact[:exact.index("\ndef ", 1)]  # the exact queue's tag step
    assert source.index("        exact_queue_release(version, tag, timeout)\n") < source.index("    at_tagged(version)\n    lift_freeze_at_tag(")
    # release_core_on_main: after its tag step, before the handoff and the publish.
    assert source.count('lambda: tag_check(version))\n    at_tagged(version)\n    hand_off_tail()\n    step("release published"') == 1
    seen: list[str] = []
    receipt: dict = {}
    module.state = lambda: receipt
    module.at_tagged("0.9.41")  # no hook set: nothing happens
    module.AT_TAGGED = seen.append
    module.at_tagged("0.9.41")
    receipt.update(version="0.9.41", finished=True, accepted=False)  # a NOT ACCEPTED release never gets a first build
    module.at_tagged("0.9.41")
    assert seen == ["0.9.41"]


def test_the_ios_stage_starts_at_the_tag_and_a_release_not_published_stops_it_not_clean(tmp_path, monkeypatch):
    import threading

    from steuermaschine_heinzel.native import release_ios

    rt = make(tmp_path, monkeypatch, FakeGh().on("api repos/", 404))
    gates: list[str] = []
    began = threading.Event()

    def testflight(w, version, gate, proven):
        assert proven == ""  # the driver's own release on main: uploaded at the tag as before
        began.set()
        while (reason := gate(0.01)) is None:
            pass
        gates.append(reason)
        return [f"IOS NOT-CLEAN {version}: {gates[-1]}"] if gates[-1] else [f"IOS-OK {version} build 7"]

    def stops_after_the_tag(module, argv, **kwargs):
        module.at_tagged("0.9.41")
        assert began.wait(10)  # archiving while the Mac release is signed
        return 1, [], ["STOPPED: release published: timed out"]
    monkeypatch.setattr(release_ios, "stage", testflight)
    monkeypatch.setattr(area, "receipt_of", lambda module, version: ("tail", {"version": version}))
    monkeypatch.setattr(area, "run", stops_after_the_tag)
    out = invoke(rt, ["release", "resume", "0.9.41", "--live"])
    assert out.exit_code == 1 and out.stdout.splitlines()[-1] == (
        "IOS NOT-CLEAN 0.9.41: the release v0.9.41 was not published by this release call; sm release ios 0.9.41 once it is")
    # Tag, then publish: the step started at the tag is the one that confirms; the publish hook starts nothing more.
    began.clear()

    def publishes(module, argv, **kwargs):
        module.at_tagged("0.9.41")
        assert began.wait(10)
        module.at_published("0.9.41")
        return 1, [], ["STOPPED: acceptance: timed out"]
    monkeypatch.setattr(area, "run", publishes)
    out = invoke(rt, ["release", "resume", "0.9.41", "--live"])
    assert out.stdout.splitlines()[-1] == "IOS-OK 0.9.41 build 7" and gates[-1] == "" and len(gates) == 2
    # No tag (stopped before it): no build is started at all.
    monkeypatch.setattr(release_ios, "stage", lambda *a, **k: pytest.fail("TestFlight was touched without a tag"))
    monkeypatch.setattr(area, "run", lambda module, argv, **kwargs: (1, [], ["STOPPED: release PR merged: timed out"]))
    out = invoke(rt, ["release", "resume", "0.9.41", "--live"])
    assert out.exit_code == 1 and not any("IOS" in line for line in out.stdout.splitlines())


def test_a_release_call_that_raises_after_the_tag_stops_the_waiting_ios_step_at_once(tmp_path, monkeypatch):
    """Review S4 of PR 206: without `release_ended` in tell_ios_runs the step would wait for a publish that never comes."""
    import threading
    import time

    from steuermaschine_heinzel.native import release_ios

    rt = make(tmp_path, monkeypatch, FakeGh().on("api repos/", 404))
    began, stopped, reasons = threading.Event(), threading.Event(), []

    def testflight(w, version, gate, proven):
        assert proven == ""  # the driver's own release on main: uploaded at the tag as before
        began.set()
        while (reason := gate(0.05)) is None:
            pass
        reasons.append((reason, time.monotonic()))
        stopped.set()
        return [f"IOS NOT-CLEAN {version}: {reason}"]

    def broken(module, argv, **kwargs):
        module.at_tagged("0.9.41")
        assert began.wait(10)
        raise RuntimeError("GitHub answered nonsense")
    monkeypatch.setattr(release_ios, "stage", testflight)
    monkeypatch.setattr(area, "receipt_of", lambda module, version: ("tail", {"version": version}))
    monkeypatch.setattr(area, "run", broken)
    raised = time.monotonic()
    with pytest.raises(RuntimeError, match="GitHub answered nonsense"):
        invoke(rt, ["release", "resume", "0.9.41", "--live"])
    assert stopped.wait(10) and reasons[0][0] == "the release v0.9.41 was not published by this release call; sm release ios 0.9.41 once it is"
    assert reasons[0][1] - raised < 5  # promptly, not after ios_publish_wait_minutes


def test_a_tag_hook_that_raises_never_stops_the_release(tmp_path, monkeypatch, capsys):
    from steuermaschine.native import NativeRuntime, using

    rt = make(tmp_path, monkeypatch, FakeGh())
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        module = area.runner()
    module.state = dict
    module.AT_TAGGED = lambda version: (_ for _ in ()).throw(RuntimeError("no thread"))
    module.at_tagged("0.9.41")  # said, not raised: the freeze is lifted right after it
    assert "ios: the TestFlight step was not started at the tag (RuntimeError: no thread); the release goes on" in capsys.readouterr().out


def test_a_release_candidate_driven_by_sm_release_starts_its_ios_step_at_the_tag_and_confirms_at_publish(tmp_path, monkeypatch):
    """Bead muuat: `sm release X.Y.ZrcN` hands the candidate to both TestFlight hooks (no rc skip): archive at the tag,
    confirm once the pre-release is published."""
    import threading

    from steuermaschine_heinzel.native import release_ios

    rt = make(tmp_path, monkeypatch, FakeGh())
    seen: list[tuple[str, str | None]] = []
    began = threading.Event()

    def testflight(w, version, gate, proven):
        assert proven == ""  # the driver's own release on main: uploaded at the tag as before
        began.set()  # archive and upload run from the tag on
        seen.append((version, gate(30)))  # "" once the publish hook ran
        return [f"IOS-OK {version} build 40 (TestFlight 0.9.99 (40)) IN_BETA_TESTING in the internal TestFlight group"]

    def run(module, argv, **kwargs):
        assert argv[0] == "0.9.99rc1"
        module.AT_TAGGED("0.9.99rc1")  # what the runner calls at the tag and after `release published`
        assert began.wait(5)  # started at the tag, not only at the publish
        module.AT_PUBLISHED("0.9.99rc1")
        return 0, ["PUBLISHED 0.9.99rc1"], []
    monkeypatch.setattr(release_ios, "stage", testflight)
    monkeypatch.setattr(area, "receipt_of", lambda module, version: ("tail", dict(version="0.9.99rc1", finished=True, accepted=True)))
    monkeypatch.setattr(area, "run", run)
    token = area.IOS_AT_PUBLISH.set(True)
    try:
        out = invoke(rt, ["release", "resume", "0.9.99rc1"])
    finally:
        area.IOS_AT_PUBLISH.reset(token)
    assert seen == [("0.9.99rc1", "")], out.stdout
    assert "IOS-OK 0.9.99rc1 build 40 (TestFlight 0.9.99 (40)) IN_BETA_TESTING in the internal TestFlight group" in out.stdout
