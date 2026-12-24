"""A release candidate cut on its own release branch (setting rc_path = branch): what sm approves for signing, the
follower from the dispatch to the published pre-release, and the RC timer on that path. GitHub is a table of paths."""

import contextlib
import fcntl
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import release_rows
from test_native_rc_timer import NOW, facts_for, lane, run
from test_native_release_ci import make
from test_native_release_rc import SHA, ready

from steuermaschine import native as native_mod
from steuermaschine.engine import Refuse, Wait
from steuermaschine.github import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine.native import using
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, invoke
from steuermaschine_heinzel.native import rc_follow, rc_timer, release_drive, release_rc
from steuermaschine_heinzel.native.queue_lib import wire
from steuermaschine_heinzel.native.release_lib import one_release, rc, rc_branch, republish, signing

REPO = "helmut-hoffer-von-ankershoffen/heinzel"
VERSION, TAG = "0.9.99rc17", "v0.9.99rc17"
STAMP, BASE, OTHER, TAG_OBJECT, MAIN = "a" * 40, "b" * 40, "d" * 40, "e" * 40, "f" * 40
FORK = {"full_name": "someone/heinzel"}


class Github:
    """The approver's world: GitHub's records (`api`), and the local git, gh and Core main's scripts (`said`)."""

    def __init__(self):
        self.run = {"id": 7, "path": rc_branch.PUBLISH, "event": "push", "head_branch": TAG, "head_sha": STAMP, "run_attempt": 1,
                    "head_repository": {"full_name": REPO}}
        self.pending = [{"environment": {"id": 5, "name": signing.ENVIRONMENT}, "current_user_can_approve": True}]
        self.cut = {"id": 9, "status": "completed", "path": rc_branch.CUT, "event": "workflow_dispatch", "head_branch": "main", "conclusion": "success",
                    "head_repository": {"full_name": REPO}}
        self.keys, self.variables = [{"id": 1}], [{"name": "RELEASE_CHANNELS", "value": "rc"}, {"name": "RELEASE_HOLD", "value": " "}]
        self.artifacts = [{"expired": False, "workflow_run": {"id": 9}}]
        self.bundle = f"{TAG_OBJECT} refs/tags/{TAG}\n"
        self.said = {"cat-file": "tag", f"refs/tags/{TAG}^{{commit}}": STAMP, f"refs/remotes/origin/release/{TAG}": STAMP, f"{STAMP}^1": BASE,
                     f"refs/tags/{TAG}": TAG_OBJECT, "verify": STAMP, "-c": "", "ready": json.dumps({"push": True, "missing": []})}
        self.commands = FakeCommands()
        self.commands.on(["git"], self.git)
        self.commands.on(["uv"], self.script)
        self.commands.on(["gh", "run", "download"], Result(0))
        self.posts, self.lines, self.told, self.alarms = [], [], {}, []
        self.releases, self.silent = [], ""
        self.commands.on(["gh", "api"], self.asked)

    def answer(self, key):
        value = self.said[key]
        return value if isinstance(value, Result) else Result(0, f"{value}\n")

    def git(self, argv):
        if argv[3] == "rev-parse":
            return self.answer(argv[4])
        if argv[3] == "bundle":
            return Result(0, self.bundle)
        return self.answer(argv[3]) if argv[3] in self.said else Result(0)

    def script(self, argv):
        return self.answer(next(word for word in ("verify", "ready", "-c") if word in argv))

    def ghj(self, *args, default=None):
        path = args[1].removeprefix(f"repos/{REPO}/")
        table = {"actions/runs?status=waiting&event=push&per_page=20": {"workflow_runs": [self.run]}, "actions/runs/7/pending_deployments": self.pending,
                 "keys?per_page=100": self.keys, "actions/variables?per_page=100": {"total_count": len(self.variables or []), "variables": self.variables},
                 "actions/artifacts?name=candidate-stamp&per_page=30": {"artifacts": self.artifacts}, "actions/runs/9": self.cut}
        found = table.get(path)
        return default if found is None else found

    def asked(self, argv):
        """`gh api` for the release of one tag; no answer to a question that names `silent`."""
        if self.releases is None or (self.silent and self.silent in " ".join(argv)):
            return Result(1, "", "gh: Server Error (HTTP 502)")
        found = release_rows.answer(self.releases, argv[2:])
        return Result(0, json.dumps(found)) if found is not None else Result(1, '{"message": "Not Found"}', "gh: Not Found (HTTP 404)")

    def get(self, path):
        return self.ghj("api", f"repos/{REPO}/{path}")

    def approve(self, now=1000.0, core=Path("/core")):
        signing.approve_candidate(TAG, REPO, lambda *a: (self.posts.append(a), (0, ""))[1], self.ghj, self.lines.append, self.told, self.commands, core, now,
                                  self.alarms.append)
        return self.posts

    def removed(self):
        return [Path(c[-1]).name for c in self.commands.calls if c[3:5] == ["worktree", "remove"]]


def test_the_verified_tag_run_of_a_candidate_is_approved_for_the_signing_environment_only():
    hub = Github()
    posts = hub.approve()
    assert len(posts) == 1 and f"repos/{REPO}/actions/runs/7/pending_deployments" in posts[0]
    assert "environment_ids[]=5" in posts[0] and "state=approved" in posts[0] and hub.lines[0].startswith("ok   signing approved for run 7 (v0.9.99rc17")
    assert hub.removed() == ["main", "stamp"]


def test_every_check_runs_mains_scripts_from_mains_checkout_and_the_stamps_policy_only_after_the_source_rule():
    hub = Github()
    hub.approve()
    added = {Path(c[-2]).name: c[-1] for c in hub.commands.calls if c[3:5] == ["worktree", "add"]}
    assert added == {"main": "refs/remotes/origin/main", "stamp": f"refs/tags/{TAG}^{{commit}}"}
    scripts = [c for c in hub.commands.calls if c[0] == "uv"]
    assert [next(w for w in ("verify", "-c", "ready") if w in c) for c in scripts] == ["verify", "-c", "ready"]
    assert all("/main/scripts/" in next(w for w in c if w.endswith(".py")) and "/stamp/scripts/" not in " ".join(c) for c in scripts)
    assert scripts[0][-1] == BASE and scripts[1][-2:] == [BASE, "ask"] and scripts[1][-3].endswith("/main/scripts/release_signing_policy.py")


@pytest.mark.parametrize(("change", "why"), [
    (lambda h: h.run.update(event="workflow_dispatch"), "is not the Publish run"),
    (lambda h: h.run.update(head_repository=FORK), "is not the Publish run"),
    (lambda h: h.run.update(run_attempt=4), "past the limit"),
    (lambda h: h.run.update(run_attempt=None), "past the limit"),
    (lambda h: h.pending.append({"environment": {"id": 6, "name": "pypi"}, "current_user_can_approve": True}), "other environments"),
    (lambda h: h.pending[0].update(current_user_can_approve=False), "may not approve"),
    (lambda h: h.keys.append({"id": 2}), "exactly one deploy key"),
    (lambda h: setattr(h, "keys", None), "exactly one deploy key"),
    (lambda h: setattr(h, "variables", None), "variables cannot be read"),
    (lambda h: h.variables[1].update(value="tag"), "RELEASE_HOLD is set"),
    (lambda h: h.said.update({"fetch": Result(128, "", "fatal: couldn't find remote ref")}), "git fetch: fatal"),
    (lambda h: h.said.update({"worktree": Result(128, "", "fatal: no space")}), "git worktree: fatal"),
    (lambda h: h.said.update({"cat-file": "commit"}), "not annotated"),
    (lambda h: h.run.update(head_sha=OTHER), "the run is not at the tagged commit"),
    (lambda h: h.said.update({f"refs/tags/{TAG}^{{commit}}": OTHER}), "the tag and its release branch differ"),
    (lambda h: h.said.update({f"refs/remotes/origin/release/{TAG}": OTHER}), "the tag and its release branch differ"),
    (lambda h: h.said.update(verify=Result(1, "", "refused: The stamp changes more")), "source rule refuses the tag: refused: The stamp changes more"),
    (lambda h: h.said.update(verify=OTHER), "names another commit"),
    (lambda h: h.said.update({"-c": Result(1, "", "PolicyError: main is red")}), "base rule refuses bbbbbbbbb: PolicyError: main is red"),
    (lambda h: h.said.update(ready=json.dumps({"push": False, "missing": ["no rule"]})), "release settings are missing: no rule"),
    (lambda h: h.said.update(ready="{}"), "release settings are missing"),
    (lambda h: h.said.update(ready="no json"), "unreadable evidence (JSONDecodeError"),
    (lambda h: h.cut.update(conclusion="failure"), "no green cut run"),
    (lambda h: h.cut.update(head_branch="topic"), "no green cut run"),
    (lambda h: h.cut.update(path=".github/workflows/other.yml"), "no green cut run"),
    (lambda h: h.cut.update(head_repository=FORK), "no green cut run"),
    (lambda h: h.artifacts[0].update(expired=True), "no green cut run"),
    (lambda h: setattr(h, "artifacts", None), "no green cut run"),
    (lambda h: setattr(h, "bundle", f"{OTHER} refs/tags/{TAG}\n"), "the deploy key may have been used elsewhere"),  # the same commit, another tag
    (lambda h: h.commands.on(["gh", "run", "download"], Result(1, "", "gone")), "stamp of cut run 9 cannot be read: gone"),
])
def test_anything_else_waits_for_a_person_and_says_why_once(change, why):
    hub = Github()
    change(hub)
    assert hub.approve() == [] and len(hub.lines) == 1 and hub.lines[0].startswith("signing run 7 waits for a person: ") and why in hub.lines[0], hub.lines
    assert len(hub.alarms) == 1 and why in hub.alarms[0]  # a person hears it at the first refusal, not after two hours
    calls = len(hub.commands.calls)
    assert hub.approve(now=1100.0) == [] and len(hub.commands.calls) == calls  # not checked again at every look
    assert hub.approve(now=1000.0 + signing.CHECK_AGAIN) == [] and len(hub.lines) == 1
    assert not [c for c in hub.commands.calls if c[3:5] == ["worktree", "add"]] or "stamp" in hub.removed()


POLICY = '''import json, sys
BASE_WAIT, BASE_POLL = 1200, 60
NEEDS, STATE = {needs}, {state!r}
class Wait(Exception): pass
class PolicyError(Exception): pass
def tested_base(parent):
    began = now = json.load(open(STATE))  # the simulated clock, in seconds
    while now < NEEDS or {red}:
        why = PolicyError(f"main is red at {{parent[:9]}}") if {red} else Wait("the push run on " + parent[:9] + " failed its first attempt; waiting for its retry")
        if {red} or now + BASE_POLL > began + BASE_WAIT:
            raise PolicyError(f"the base rule does not admit {{parent[:9]}}: Wait: {{why}}") from why
        now += BASE_POLL
        json.dump(now, open(STATE, "w"))
'''


class WaitingCore(Github):
    """Core main's base rule as a real script, started with sm's own snippet; it waits on a simulated clock."""

    def __init__(self, tmp_path, needs, red=False, policy=POLICY):
        super().__init__()
        self.clock, self.timeouts = tmp_path / "clock", []
        self.clock.write_text("0")
        self.policy = policy.format(needs=needs, state=str(self.clock), red=red)
        plain = self.commands.run

        def run(argv, cwd=None, timeout=None, env=None):
            if argv[3:5] == ["worktree", "add"] and argv[-2].endswith("/main"):
                (Path(argv[-2]) / "scripts").mkdir(parents=True)
                (Path(argv[-2]) / "scripts" / "release_signing_policy.py").write_text(self.policy)
            if "-c" not in argv:
                return plain(argv, cwd=cwd, timeout=timeout, env=env)
            before = json.loads(self.clock.read_text())
            done = subprocess.run([sys.executable, *argv[argv.index("-c"):]], capture_output=True, text=True, check=False)
            self.timeouts.append(timeout)
            if json.loads(self.clock.read_text()) - before > timeout:  # what the real runner does
                return Result(124, "", f"timed out after {timeout}s: uv")
            return Result(done.returncode, done.stdout, done.stderr)

        self.commands.run = run


def test_a_base_whose_retry_takes_six_minutes_is_waited_for_said_and_approved_without_an_alarm(tmp_path):
    hub = WaitingCore(tmp_path, needs=360)
    assert len(hub.approve()) == 1 and hub.alarms == []
    assert hub.lines[0] == "wait main's base rule on bbbbbbbbb, at most 20 min: the push run on bbbbbbbbb failed its first attempt; waiting for its retry"
    assert len(hub.lines) == 2 and hub.lines[1].startswith("ok   signing approved for run 7")
    assert json.loads(hub.clock.read_text()) == 360 and hub.timeouts == [300, 1500]  # Core's own 1200 and the time of its reads


def test_only_the_end_of_the_wait_or_a_refusal_alarms(tmp_path):
    hub = WaitingCore(tmp_path, needs=99999)
    assert hub.approve() == [] and len(hub.alarms) == 1 and "main's base rule refuses bbbbbbbbb" in hub.alarms[0] and "waiting for its retry" in hub.alarms[0]
    assert json.loads(hub.clock.read_text()) == 1200 and hub.lines[0].startswith("wait ")
    hub = WaitingCore(tmp_path, needs=0, red=True)
    assert hub.approve() == [] and len(hub.alarms) == 1 and "main is red at bbbbbbbbb" in hub.alarms[0]
    assert hub.timeouts == [300] and len(hub.lines) == 1  # refused at once: nothing is waited for
    hub = WaitingCore(tmp_path, needs=360, policy=POLICY.replace("BASE_WAIT, BASE_POLL = 1200, 60", "BASE_WAIT = 600 * 2; BASE_POLL = 60"))
    assert hub.approve() == [] and "Core names no BASE_WAIT" in hub.alarms[0]


def test_a_hold_set_while_the_base_rule_waits_stops_the_approval(tmp_path):
    hub = WaitingCore(tmp_path, needs=360)
    say = hub.lines.append
    hub.lines = SimpleNamespace(append=lambda line: (say(line), hub.variables[1].update(value="tag")))
    assert hub.approve() == [] and hub.alarms == ["RELEASE_HOLD is set"]


@pytest.mark.parametrize(("text", "seconds"), [
    ("BASE_WAIT, BASE_POLL = 1200, 60", 1200), ("BASE_WAIT = 900", 900), ("X = 1\nA = BASE_WAIT = 60", 60), ("BASE_WAIT = 86400", rc_branch.BASE_WAIT_CAP),
    ("BASE_WAIT = -5", 0), ("BASE_WAIT = '1200'", 0), ("OTHER = 1", 0), ("def broken(", 0), (None, 0)])
def test_the_length_of_the_wait_is_cores_own_number_with_a_cap(tmp_path, text, seconds):
    policy = tmp_path / "release_signing_policy.py"
    if text is not None:
        policy.write_text(text)
    assert rc_branch.base_wait(policy) == seconds


def test_a_refused_run_is_approved_once_its_evidence_is_there():
    hub = Github()
    hub.cut.update(status="in_progress", conclusion=None)  # the cut run is just ending: a short wait, nobody is alarmed
    assert hub.approve() == [] and hub.alarms == [] and "still ending" in hub.lines[0]
    hub.cut.update(status="completed", conclusion="success")
    assert len(hub.approve(now=1030.0)) == 1


PLAIN = "v0.9.100"


def as_plain(hub):
    """The same candidate under a plain number."""
    hub.run.update(head_branch=PLAIN)
    hub.variables[0].update(value="beta")
    hub.said = {key.replace(TAG, PLAIN): value for key, value in hub.said.items()}
    hub.bundle = hub.bundle.replace(TAG, PLAIN)
    return hub


def approve_plain(hub):
    signing.approve_candidate(PLAIN, REPO, lambda *a: (hub.posts.append(a), (0, ""))[1], hub.ghj, hub.lines.append, hub.told, hub.commands, Path("/core"), 1000.0, hub.alarms.append)
    return hub.posts


def test_a_candidate_with_a_plain_number_is_proven_like_any_other_and_core_judges_the_number():
    hub = as_plain(Github())
    hub.releases = [row("v0.9.99"), row(PLAIN, draft=True)]
    assert len(approve_plain(hub)) == 1 and hub.alarms == []
    verify = next(c for c in hub.commands.calls if "verify" in c)
    assert verify[-4:] == ["--base", BASE, "--channels", "beta"]  # without beta Core refuses a plain tag
    hub = Github()
    hub.approve()
    assert "--channels" not in next(c for c in hub.commands.calls if "verify" in c)  # an older Core has no such option


@pytest.mark.parametrize(("change", "why"), [
    (lambda h: h.releases.append({"id": 7, "tag_name": PLAIN, "draft": False, "prerelease": True}), "is public already"),
    (lambda h: setattr(h, "releases", None), "cannot be read"),
    (lambda h: h.said.update(verify=Result(1, "", "refused: 'v0.9.100' is not a release candidate tag")), "is not a release candidate tag"),
    (lambda h: h.said.update({f"refs/remotes/origin/release/{PLAIN}": OTHER}), "the tag and its release branch differ"),  # a release's tag on main has no such branch
    (lambda h: setattr(h, "bundle", ""), "no green cut run"),
])
def test_a_plain_tag_that_is_no_unpublished_candidate_is_never_signed(change, why):
    hub = as_plain(Github())
    change(hub)
    assert approve_plain(hub) == [] and len(hub.alarms) == 1 and why in hub.alarms[0], hub.alarms


def row(tag, *, draft=False, **more):
    return {"id": abs(hash(tag)) % 10**8 + 1, "tag_name": tag, "draft": draft, "prerelease": True, "published_at": None if draft else "2026-12-23T05:24:37Z", "assets": [], **more}


@pytest.mark.parametrize("drafts", [0, 40, 3500])
def test_a_public_candidate_is_never_signed_again_and_a_new_one_always_is_however_many_drafts_there_are(drafts):
    """GitHub shows a token that may write all drafts first: with 30 of them the one page that was read held no published
    release at all (bead fzr3n; 24 on 23 December 2026). And a list that is read whole ends somewhere."""
    others = [row(f"v0.9.99rc{n}", draft=True) for n in range(drafts)]
    hub = as_plain(Github())
    hub.releases = [*others, row(PLAIN)]
    assert approve_plain(hub) == [] and len(hub.alarms) == 1 and "is public already: its files are signed once" in hub.alarms[0]
    hub = as_plain(Github())
    hub.releases = others
    assert len(approve_plain(hub)) == 1 and hub.alarms == []


@pytest.mark.parametrize(("more", "signed"), [
    ({}, True), ({"assets": [{"name": "heinzel.whl"}]}, True),  # what a Publish leaves that failed
    ({"published_at": "2026-12-22T07:21:58Z"}, False), ({"assets": [{"name": "acceptance.json"}]}, False)])  # v0.9.99rc24 has both
def test_a_candidate_that_was_public_and_is_hidden_now_is_never_signed_again(more, signed):
    """Core hides superseded candidates as drafts, plain numbers too; people have the files (review of 3519e1f5, B1)."""
    hub = as_plain(Github())
    hub.releases = [row(PLAIN, draft=True, **more)]
    assert len(approve_plain(hub)) == signed
    assert signed or "was public already and hidden now: its files are signed once" in hub.alarms[0]


@pytest.mark.parametrize("silent", ["graphql", "releases/7"])
def test_no_clear_answer_signs_nothing(silent):
    hub = as_plain(Github())
    hub.releases, hub.silent = [row(PLAIN, draft=True, id=7)], silent
    assert approve_plain(hub) == [] and "is public already cannot be read" in hub.alarms[0]
    for wrong in ({"data": {"repository": None}}, {"data": {"repository": {"release": None}}, "errors": [{}]}, {"data": {"repository": {"release": {"databaseId": "x"}}}}, []):
        with pytest.raises(one_release.Unread):
            one_release.named(lambda args, wrong=wrong: wrong if args[0] == "graphql" else None, "o/r", "v1.2.3")


def test_the_channel_variable_is_what_mains_readiness_judges():
    hub = Github()
    hub.approve()
    assert next(c for c in hub.commands.calls if "ready" in c)[-1] == "rc"
    hub = Github()
    hub.variables = []  # switched off meanwhile: Core's own readiness refuses it
    hub.approve()
    assert next(c for c in hub.commands.calls if "ready" in c)[-1] == ""


def tagged_at(status):
    return {f"git/ref/tags/{TAG}": {"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": TAG_OBJECT}},
            f"git/tags/{TAG_OBJECT}": {"object": {"type": "commit", "sha": STAMP}}, "git/ref/heads/main": {"object": {"sha": MAIN}},
            f"compare/{STAMP}...{MAIN}": {"status": status}}


@pytest.mark.parametrize("status", ["ahead", "identical"])
def test_a_tag_on_main_needs_no_proof_one_off_main_does_and_both_name_the_one_commit(status):
    hub = Github()
    answers = tagged_at(status)
    get = lambda path: answers.get(path) or hub.get(path)  # noqa: E731
    assert rc_branch.proven_commit(TAG, REPO, get, hub.commands, Path("/core")) == STAMP and hub.commands.calls == []
    answers[f"compare/{STAMP}...{MAIN}"] = {"status": "diverged"}
    assert rc_branch.proven_commit(TAG, REPO, get, hub.commands, Path("/core")) == STAMP and hub.commands.calls
    answers[f"git/tags/{TAG_OBJECT}"] = {"object": {"type": "commit", "sha": OTHER}}
    answers[f"compare/{OTHER}...{MAIN}"] = {"status": "diverged"}
    with pytest.raises(rc_branch.Refused, match="moved while it was proven"):
        rc_branch.proven_commit(TAG, REPO, get, hub.commands, Path("/core"))
    answers = tagged_at("diverged")
    hub.bundle = ""
    with pytest.raises(rc_branch.Refused, match="no green cut run"):
        rc_branch.proven_commit(TAG, REPO, get, hub.commands, Path("/core"))
    for path in list(answers):
        with pytest.raises(rc_branch.Refused, match="cannot be read"):
            rc_branch.proven_commit(TAG, REPO, lambda p, path=path: None if p == path else answers.get(p), hub.commands, Path("/core"))


def test_a_branch_with_the_tags_name_never_stands_in_for_the_tag():
    """GitHub answers `commits/NAME` with the branch when a branch and a tag share NAME: at a commit of main it looked reviewed."""
    hub = Github()
    hub.bundle = ""
    answers = tagged_at("diverged") | {f"commits/{TAG}": {"sha": MAIN}, f"compare/{MAIN}...main": {"status": "identical"},
                                       f"compare/{MAIN}...{MAIN}": {"status": "identical"}}
    get = lambda path: answers.get(path) or hub.get(path)  # noqa: E731
    assert rc_branch.tag_commit(TAG, get) == STAMP and rc_branch.on_main(STAMP, get) is False
    with pytest.raises(rc_branch.Refused, match="no green cut run"):
        rc_branch.proven_commit(TAG, REPO, get, hub.commands, Path("/core"))
    for ref in ({"ref": f"refs/tags/{TAG}x", "object": {"type": "commit", "sha": STAMP}}, {"ref": f"refs/tags/{TAG}", "object": {"type": "tree", "sha": STAMP}}, []):
        assert rc_branch.tag_commit(TAG, {f"git/ref/tags/{TAG}": ref}.get) == ""


def test_no_core_repository_another_tag_or_nothing_pending_approves_nothing():
    hub = Github()
    assert hub.approve(core=None) == [] and "set queue_core_repo" in hub.lines[0]
    for change in (dict(head_branch="v0.9.99rc16"), dict(path=signing.WORKFLOW)):
        hub = Github()
        hub.run.update(change)
        assert hub.approve() == [] and hub.lines == []
    hub = Github()
    hub.pending = []
    assert hub.approve() == [] and hub.lines == []
    assert str(rc_branch.mismatch("v0.9.99.dev1", {}, [], REPO, signing.ENVIRONMENT, dict().get, None, None)) == "the tag is no build"


# ----------------------------------------------------------------------------- the follower
class TestflightStep:
    made: list = []

    def __init__(self):
        self.calls = []
        TestflightStep.made.append(self)

    @property
    def started(self):
        return bool(self.calls)

    def start(self, version, proven=""):
        self.calls.append(("start", version, proven))

    def at_published(self, version):
        self.calls.append(("published", version))

    def lines(self):
        return ["IOS-OK"]


@pytest.fixture
def gh():
    return FakeGh()


@pytest.fixture
def rt(tmp_path, monkeypatch, gh):
    rt = make(tmp_path, monkeypatch, gh)
    monkeypatch.setattr(rc_follow.statedir, "path", lambda name: tmp_path / name)
    monkeypatch.setattr(rc_follow.release_ios, "Stage", TestflightStep)
    TestflightStep.made = []
    rt.alarms, rt.started = {}, []
    monkeypatch.setattr(wire, "raise_alarm", lambda key, level, text, source="queue": rt.alarms.__setitem__(key, text))
    monkeypatch.setattr(wire, "clear_alarm", lambda key, source="queue": rt.alarms.pop(key, None) is not None)
    monkeypatch.setattr(rc_follow, "start", lambda: rt.started.append(1))
    rt.waits = lambda: None  # what happens while main's base rule waits
    rt.proofs = [STAMP]  # what the origin proof answers, one after another; the last one stays

    def proof(tag, repo, get, commands, core, say, pause):
        with pause():  # main's base rule waits
            rt.waits()
        answer = rt.proofs.pop(0) if len(rt.proofs) > 1 else rt.proofs[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(rc_branch, "proof", proof)
    return rt


def request(rt, state=rc.CUTTING, version=VERSION, **fields):
    at = datetime.fromtimestamp(rt.providers.clock.now() - 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [{"at": at, "commit": BASE, "version": version, "state": state, **fields}, {"at": "old", "version": "0.9.99rc3"}]
    rt.providers.store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, {"requests": rows})


def stored(rt):
    return rt.providers.store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)["requests"][0]


def followed(rt, *args):
    out = invoke(rt, ["--format", "json", "release", "rc-follow", *args])
    return rc_follow.RcFollowed.model_validate(json.loads(out.stdout)), out.exit_code


CUT_RUN = "actions/workflows/candidate.yml/runs"


def on_github(gh, monkeypatch, steps):
    """GitHub answers each look of the follower with the next step's facts; the last one stays."""
    looks = iter(steps)
    now = {}
    real = rc_follow.runtime

    def advance(*_):
        now.clear()
        now.update(next(looks, steps[-1]))
        gh.on(f"git/ref/tags/{now.get('tag', TAG)}", {"ref": "x"} if now.get("tagged") else 404)
        gh.on(CUT_RUN, {"workflow_runs": now.get("cut", [])})
        gh.on("run view 1", now.get("log", '{"base": "b", "version": "0.9.99rc17"}'))
        gh.on("releases/tags/", now.get("release", 404))
        gh.on("actions/workflows/publish.yml/runs", {"workflow_runs": now.get("publish", [])})
        gh.on("runs?status=waiting", {"workflow_runs": []})

    advance()
    clock = real().providers.clock
    slept = clock.sleep
    monkeypatch.setattr(clock, "sleep", lambda seconds: (slept(seconds), advance()))


GREEN, RED = [{"id": 1, "status": "completed", "conclusion": "success"}], [{"id": 1, "status": "completed", "conclusion": "failure"}]
RUNNING = [{"id": 1, "status": "in_progress", "conclusion": None}]
PUBLIC = {"published_at": "2026-12-22T10:10:00Z", "draft": False}


def test_a_cut_is_followed_to_its_publication_with_testflight_from_the_tag(rt, gh, monkeypatch):
    request(rt)
    rt.alarms[rc_follow.ALARM] = "BUILD NOT PUBLISHED: an older one"  # a newer build is out: nobody has to act on it any more
    with using(rt):
        on_github(gh, monkeypatch, [{"cut": RUNNING}, {"tagged": True, "publish": RUNNING}, {"tagged": True, "release": {**PUBLIC, "draft": True}, "publish": GREEN},
                                    {"tagged": True, "release": PUBLIC}])
        done, code = followed(rt)
    assert code == 0 and stored(rt)["tagged"] is True and done.state == rc.PUBLISHED and done.lines[-1] == f"BUILD PUBLISHED v{VERSION}" and "IOS-OK" in done.lines
    assert stored(rt)["state"] == rc.PUBLISHED and rt.alarms == {}
    assert TestflightStep.made[0].calls == [("start", VERSION, STAMP), ("published", VERSION)]


def test_nothing_of_the_tag_is_built_before_its_origin_is_proven_and_a_refusal_alarms_at_once(rt, gh, monkeypatch):
    request(rt, rc.TAGGED)
    rt.proofs = [rc_branch.NotYet("the cut run is still ending"), rc_branch.Refused("no green cut run of main made this tag"), STAMP]
    seen = []
    with using(rt):
        on_github(gh, monkeypatch, [{"tagged": True}] * 14 + [{"tagged": True, "release": PUBLIC}])
        sleep = rt.providers.clock.sleep
        monkeypatch.setattr(rt.providers.clock, "sleep", lambda s: (seen.append((dict(rt.alarms), list(TestflightStep.made[0].calls))), sleep(s)))
        _, code = followed(rt)
    assert seen[0] == ({}, [])  # a short wait: no alarm, and nothing started
    assert "no green cut run of main made this tag" in seen[1][0][rc_follow.REFUSED] and seen[1][1] == []
    assert all(calls == [] for _, calls in seen[1:10])  # five minutes until the next look
    assert code == 0 and TestflightStep.made[0].calls == [("start", VERSION, STAMP), ("published", VERSION)] and rc_follow.REFUSED not in rt.alarms


@pytest.mark.parametrize("taken", [True, False])
def test_an_approval_that_github_took_ends_an_earlier_refusal(rt, gh, monkeypatch, taken):
    request(rt, rc.TAGGED)
    looks = [lambda refused: bool(refused("main's base rule refuses bbbbbbbbb")), lambda refused: taken]
    monkeypatch.setattr(signing, "approve_candidate", lambda *a: (looks.pop(0) if len(looks) > 1 else looks[0])(a[-1]))
    with using(rt):
        on_github(gh, monkeypatch, [{"tagged": True, "publish": RUNNING}, {"tagged": True, "publish": RUNNING}, {"tagged": True, "release": PUBLIC}])
        assert followed(rt)[1] == 0
    assert (rc_follow.REFUSED in rt.alarms) is not taken


def test_an_unproven_tag_that_is_published_anyway_never_reaches_testflight(rt, gh, monkeypatch):
    request(rt, rc.TAGGED)
    rt.proofs = [rc_branch.Refused("no green cut run")]
    with using(rt):
        on_github(gh, monkeypatch, [{"tagged": True, "release": PUBLIC}])
        assert followed(rt)[1] == 0
    assert TestflightStep.made[0].calls == [] and rc_follow.REFUSED in rt.alarms


def lock_free(rt):
    """Whether a switch of the live sm would get the writers' lock now."""
    with (Path(rt.project.home) / "writers.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def test_the_follower_waits_without_the_writers_lock_also_beside_its_testflight_step(rt, gh, monkeypatch):
    """For half an hour per candidate no switch of the live sm found a gap (24 December 2026)."""
    request(rt)
    seen = []
    rt.waits = lambda: seen.append(("base rule", lock_free(rt)))
    with using(rt):
        on_github(gh, monkeypatch, [{"cut": RUNNING}, {"tagged": True}, {"tagged": True}, {"tagged": True, "release": PUBLIC}])
        sleep = rt.providers.clock.sleep
        monkeypatch.setattr(rt.providers.clock, "sleep", lambda s: (seen.append((TestflightStep.made[0].started, lock_free(rt))), sleep(s)))
        monkeypatch.setattr(TestflightStep, "lines", lambda self: seen.append(("processing", lock_free(rt))) or ["IOS-OK"])
        assert followed(rt)[1] == 0
    assert seen == [(False, True), (False, True), ("base rule", True), (True, True), ("processing", True)]


def test_a_follower_with_a_running_testflight_step_goes_on_after_a_switch(rt, gh, monkeypatch):
    """The archive ends with its process: the version that began it follows the candidate to its publication."""
    request(rt)
    live = ["/releases/a"]
    monkeypatch.setattr(native_mod, "_release", lambda: live[-1])
    with using(rt):
        on_github(gh, monkeypatch, [{"tagged": True}, {"tagged": True}, {"tagged": True, "release": PUBLIC}])
        sleep = rt.providers.clock.sleep
        monkeypatch.setattr(rt.providers.clock, "sleep", lambda s: (live.append("/releases/b") if TestflightStep.made[0].started else None, sleep(s)))
        assert followed(rt)[1] == 0
    assert live[-1] == "/releases/b" and [c[0] for c in TestflightStep.made[0].calls] == ["start", "published"]


@pytest.mark.parametrize("while_", ["cutting", "base rule", "refusal"])
def test_a_follower_whose_state_another_version_moved_ends_and_leaves_the_request_to_the_new_one(rt, gh, monkeypatch, while_):
    request(rt, rc.CUTTING if while_ == "cutting" else rc.TAGGED)
    before, live = stored(rt), ["/releases/a"]
    monkeypatch.setattr(native_mod, "_release", lambda: live[-1])
    log = Path(rt.project.home) / native_mod.STATE_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("1 /old/queue -> /new/queue\n")
    os.utime(log, (rt.providers.clock.now(),) * 2)
    rt.waits = lambda: live.append("/releases/b")
    if while_ == "refusal":
        rt.proofs = [rc_branch.Refused("main is red")]
    with using(rt):
        on_github(gh, monkeypatch, [{"cut": RUNNING} if while_ == "cutting" else {"tagged": True}])
        if while_ == "cutting":
            sleep = rt.providers.clock.sleep
            monkeypatch.setattr(rt.providers.clock, "sleep", lambda s: (live.append("/releases/b"), sleep(s)))
        done = invoke(rt, ["release", "rc-follow"])
        assert done.exit_code == 75 and "another sm is live now" in done.stderr, done
        assert stored(rt) == before and rt.alarms == {} and TestflightStep.made[0].calls == []  # nothing written, nothing started
        assert rc_follow.resume(rt.providers.store) and rt.started == [1]  # the queue tick starts the follower of the new version


def test_a_follower_goes_on_when_another_version_becomes_live_and_no_state_moved(rt, gh, monkeypatch):
    request(rt)
    live = ["/releases/a"]
    monkeypatch.setattr(native_mod, "_release", lambda: live[-1])
    rt.waits = lambda: live.append("/releases/b")
    with using(rt):
        on_github(gh, monkeypatch, [{"tagged": True}, {"tagged": True, "release": PUBLIC}])
        assert followed(rt)[1] == 0
    assert live[-1] == "/releases/b" and [c[0] for c in TestflightStep.made[0].calls] == ["start", "published"]


def test_the_origin_proof_of_an_approval_never_gives_the_lock_back(tmp_path, monkeypatch):
    """It runs beside the TestFlight step; only the proof before that step may pause."""
    monkeypatch.setattr(native_mod, "writers_paused", lambda: pytest.fail("the lock was given back"))
    monkeypatch.setattr(rc_follow, "writers_paused", lambda: pytest.fail("the lock was given back"))
    hub = WaitingCore(tmp_path, needs=360)
    assert len(hub.approve()) == 1 and hub.lines[0].startswith("wait main's base rule")
    paused = []

    @contextlib.contextmanager
    def pause():
        paused.append("begin")
        yield
        paused.append("end")

    (tmp_path / "clock").write_text("0")
    assert rc_branch.proof(TAG, REPO, hub.get, hub.commands, Path("/core"), hub.lines.append, pause) == STAMP and paused == ["begin", "end"]


def test_nothing_new_to_cut_ends_quietly_and_the_timer_asks_again(rt, gh, monkeypatch):
    request(rt)
    with using(rt):
        on_github(gh, monkeypatch, [{"cut": GREEN, "log": '... {"base": "b", "nothing": "the newest release already holds this base"}'}])
        done, code = followed(rt)
    assert code == 0 and done.state == rc.NOTHING and done.lines[-1].startswith("NOTHING TO CUT") and rt.alarms == {}
    assert stored(rt)["state"] == rc.NOTHING and rc_timer.branch_failed(rt.providers.store) == "" and rc_timer.cutting(rt.providers.store) == ""


def test_a_crash_is_a_failed_candidate_with_an_alert_and_is_not_repeated_in_silence(rt, gh, monkeypatch):
    request(rt)
    monkeypatch.setattr(rc_follow, "cut_run", lambda *a: (_ for _ in ()).throw(ValueError("not a version: ")))
    with using(rt):
        on_github(gh, monkeypatch, [{}])
        _, code = followed(rt)
        assert code == 1 and "its follower crashed (ValueError: not a version: )" in rt.alarms[rc_follow.ALARM] and stored(rt)["state"] == rc.FAILED
        assert not rc_follow.resume(rt.providers.store)
        request(rt)
        monkeypatch.setattr(rc_follow, "mark", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        rt.alarms.clear()
        with pytest.raises(OSError, match="disk full"):
            invoke(rt, ["release", "rc-follow"])
        assert rc_follow.ALARM in rt.alarms  # said even when the state cannot be written


def test_the_two_hours_count_from_the_request_not_from_each_start(rt, gh, monkeypatch):
    request(rt, rc.TAGGED, at="2020-01-01T00:00:00Z")
    with using(rt):
        on_github(gh, monkeypatch, [{"tagged": True, "publish": RUNNING}])
        before = rt.providers.clock.now()
        done, code = followed(rt)
        assert code == 1 and "of the request (tagged)" in done.lines[-1] and rt.providers.clock.now() == before
        request(rt, rc.TAGGED, at="2020-01-01T00:00:00Z")
        on_github(gh, monkeypatch, [{"tagged": True, "release": PUBLIC}])
        assert followed(rt)[1] == 0  # one look always comes first: it is out already


# ----------------------------------------------------------------------------- the same tag again
FAILED_RUN = {"id": 51, "status": "completed", "conclusion": "failure", "run_attempt": 1}


@pytest.fixture
def again(rt, gh, monkeypatch):
    """rc35, 23 Dec 2026: its tag stood, main was green again, and --republish knew only the releases with a receipt."""
    from steuermaschine_heinzel.native import release

    class Stop(Exception):
        pass

    w = SimpleNamespace(runs=[dict(FAILED_RUN)], public="", posted=[], answer="", after={"run_attempt": 2, "status": "in_progress", "conclusion": None})
    monkeypatch.setattr(release, "runner", lambda: SimpleNamespace(state=lambda: {"version": "0.9.98"}, Stop=Stop))

    def refuse(module, version):
        if w.public:
            raise Stop(w.public)

    monkeypatch.setattr(republish, "refuse_published", refuse)

    def post(argv):
        w.posted.append(argv)
        if w.after:
            w.runs[0].update(w.after)
        return w.answer

    gh.on("rerun-failed-jobs", post).on("actions/workflows/publish.yml/runs", lambda argv: {"workflow_runs": [dict(run) for run in w.runs]})
    w.out = [{"tagName": "v0.9.99rc16", "isDraft": False}, {"tagName": "v0.9.99rc18", "isDraft": True}, {"tagName": "app-v0.9.99", "isDraft": False}]
    gh.on("release list", lambda argv: w.out)
    request(rt, rc.FAILED, tagged=True, ended=1.0, why="its Publish run ended failure")
    rt.alarms[rc_follow.ALARM] = "BUILD NOT PUBLISHED"
    w.ask = lambda *args: invoke(rt, ["release", "resume", VERSION, "--republish", "--reason", "main's Sonar rating is A again", *args])
    return w


def test_a_failed_build_of_the_timer_is_published_again_under_the_same_tag(rt, again):
    done = again.ask()
    assert done.exit_code == 0 and f"Publish run 51 of {TAG} runs again, only its failed jobs (attempt 2 of 3); the tag is untouched" in done.stdout, done
    (sent,) = again.posted
    row = stored(rt)
    assert "actions/runs/51/rerun-failed-jobs" in " ".join(sent) and (row["state"], row["ended"], row["why"]) == (rc.TAGGED, None, "")
    assert row["republished"]["reason"] == "main's Sonar rating is A again" and not rt.alarms and rt.started == [1]
    assert rc_follow.deadline(row, 0.0) == pytest.approx(rt.providers.clock.now() + rc_follow.LIMIT_SECONDS, abs=2)  # two hours from now, not from the first request
    assert rc_timer.branch_failed(rt.providers.store) == ""  # the timer goes on


def test_the_follower_then_checks_and_approves_as_the_first_time(rt, gh, again, monkeypatch):
    assert again.ask().exit_code == 0
    with using(rt):
        on_github(gh, monkeypatch, [{"tagged": True, "publish": RUNNING}, {"tagged": True, "publish": GREEN, "release": PUBLIC}])
        out, code = followed(rt)
    assert (out.version, out.state, code) == (VERSION, rc.PUBLISHED, 0) and any("is Core's own cut" in line for line in out.lines)


def test_a_rerun_somebody_else_started_is_only_followed(rt, again):
    again.runs[0].update(run_attempt=2, status="in_progress", conclusion=None)
    assert "runs already (attempt 2 of 3)" in again.ask().stdout and not again.posted and stored(rt)["state"] == rc.TAGGED


@pytest.mark.parametrize(("change", "code", "said"), [
    ({"public": "v0.9.99rc17 is a public GitHub release already"}, 1, "public GitHub release already"), ({"run": {"run_attempt": 3}}, 1, "used its 3 attempts"),
    ({"run": {"conclusion": "success"}}, 1, "succeeded, yet"), ({"runs": []}, 1, "0 Publish runs"), ({"after": {}, "answer": 403}, 1, "nothing was started"),
    ({"after": {}}, 75, "not visible yet"), ({"runs": None}, 75, "cannot be read"),
    ({"out": None}, 75, "whether a newer build is out cannot be read")])
def test_what_cannot_be_published_again_changes_nothing_and_names_the_next_step(rt, gh, again, change, code, said):
    again.runs[0].update(change.pop("run", {}))
    for name, value in change.items():
        setattr(again, name, value)
    if again.runs is None:
        gh.on("actions/workflows/publish.yml/runs", 502)
    if again.out is None:
        gh.on("release list", 502)
    done = again.ask()
    assert done.exit_code == code and said in done.stderr and stored(rt)["state"] == rc.FAILED and rt.alarms and not rt.started
    assert "sm release build" in done.stderr or "sm why" in done.stderr or code == 75


@pytest.mark.parametrize("newer", ["public", "final", "asked", "withdrawn"])
def test_an_older_build_never_comes_out_after_a_newer_one(rt, again, newer):
    """TestFlight would offer its older content as the newest build."""
    version = "0.9.99" if newer == "final" else "0.9.99rc18"
    if newer in ("public", "final"):
        again.out = [{"tagName": f"v{version}", "isDraft": False}]
    else:
        data = rt.providers.store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)
        data["requests"].insert(0, {"version": version, "state": rc.TAGGED if newer == "asked" else rc.PUBLISHED})
        rt.providers.store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, data)
    done = again.ask()
    assert done.exit_code == 1 and f"v{version} is out or on its way" in done.stderr and not again.posted and not rt.started and rt.alarms


def test_a_build_nobody_here_asked_for_is_refused_with_the_way_that_works(rt, again, monkeypatch):
    from steuermaschine_heinzel.native import release

    rt.providers.store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, {"requests": []})
    ran = []
    monkeypatch.setattr(release, "run", lambda module, argv, **kw: ran.append(argv) or (1, [], ["STOPPED: x"]))
    monkeypatch.setattr(release.wire, "require_records", lambda: None)
    monkeypatch.setattr(release, "receipt_of", lambda module, version: ("none", {}))
    again.ask()
    assert ran and "--republish" in ran[0] and not again.posted  # the older path answers; its refusal names `sm release build`


def test_a_reason_is_asked_for_and_a_follower_at_work_is_left_alone(rt, again):
    assert invoke(rt, ["release", "resume", VERSION, "--republish", "--reason", "short"]).exit_code == 2
    with rt.providers.store.lock(rc_follow.lock_name(VERSION)):
        assert again.ask().exit_code == 75 and not again.posted


def unasked(rt, gh, tags, status="diverged"):
    gh.on("git/matching-refs/tags/v", "".join(f"refs/tags/{t}\n" for t in tags))
    for name in tags:
        gh.on(f"git/ref/tags/{name}", {"ref": f"refs/tags/{name}", "object": {"type": "commit", "sha": STAMP}})
    gh.on("/commits/v", {"sha": MAIN})  # a branch of the same name on main never hides the tag
    gh.on(f"compare/{MAIN}...{MAIN}", {"status": "identical"})
    gh.on("git/ref/heads/main", {"object": {"sha": MAIN}})
    gh.on(f"compare/{STAMP}...{MAIN}", {"status": status} if status else 500)
    with using(rt):
        return rc_follow.unasked_tags(rt)


def test_a_candidate_tag_nobody_asked_for_is_alarmed_once(rt, gh):
    old, new = ["v0.9.98", "v0.9.99rc16"], ["v0.9.98", "v0.9.99rc16", TAG]
    assert unasked(rt, gh, old) == [] and rt.alarms == {}  # the first look only learns what is there
    request(rt)
    assert unasked(rt, gh, new) == []  # a cut without a tag is open: its number may not be known yet
    request(rt, rc.TAGGED, tagged=True)
    assert unasked(rt, gh, new) == [] and rt.alarms == {}
    foreign = [*new, "v0.9.99rc18"]
    assert unasked(rt, gh, foreign, status=None) == [] and rt.alarms == {}  # unreadable: looked at again
    assert "v0.9.99rc18 was requested by nobody here" in unasked(rt, gh, foreign)[0]
    assert "BUILD TAG NOBODY ASKED FOR: v0.9.99rc18" in rt.alarms.pop(f"{rc_follow.UNASKED}:v0.9.99rc18")
    assert unasked(rt, gh, foreign) == [] and rt.alarms == {}
    assert unasked(rt, gh, [*foreign, "v0.9.99rc19"], status="ahead") == [] and rt.alarms == {}  # the older path tags on main
    gh.on("git/matching-refs/tags/v", 502)
    with using(rt):
        assert "could not be read" in rc_follow.unasked_tags(rt)[0]


def test_a_plain_tag_off_main_that_nobody_asked_for_is_alarmed_and_the_old_releases_are_not(rt, gh):
    old = ["v0.9.98", "v0.9.99rc16", "v0.9.99"]
    rt.providers.store.save(rc_follow.SEEN_KIND, rc.REQUEST_KEY, {"tags": ["v0.9.99rc16"]})  # what an older sm kept: it never looked at plain numbers
    assert unasked(rt, gh, old) == [] and rt.alarms == {} and not [c for c in gh.lines() if "compare/" in c]
    assert "v0.9.100 was requested by nobody here" in unasked(rt, gh, [*old, "v0.9.100"])[0] and f"{rc_follow.UNASKED}:v0.9.100" in rt.alarms
    rt.alarms.clear()
    assert unasked(rt, gh, [*old, "v0.9.100", "v0.9.101"], status="ahead") == [] and rt.alarms == {}  # released from main
    request(rt, rc.TAGGED, version="0.9.102", tagged=True)
    assert unasked(rt, gh, [*old, "v0.9.100", "v0.9.101", "v0.9.102", "v0.9.103.dev1"]) == [] and rt.alarms == {}


@pytest.mark.parametrize(("steps", "why"), [
    ([{"cut": RED}], "Core's cut run 1 ended failure"),
    ([{"cut": GREEN}], "pushed no tag"),
    ([{"cut": RUNNING}], "not published within 2 h of the request (no tag yet)"),
    ([{"tagged": True, "publish": RED}], "Publish run of v0.9.99rc17: run 1 ended failure; once its cause is gone: sm release resume 0.9.99rc17 --republish"),
    ([{"tagged": True, "publish": RUNNING}], "not published within 2 h of the request (tagged)"),
])
def test_a_candidate_that_does_not_get_out_fails_with_an_alert(rt, gh, monkeypatch, steps, why):
    request(rt)
    gh.on("git/matching-refs/tags/v", "refs/tags/v0.9.99rc16\n")
    with using(rt):
        on_github(gh, monkeypatch, steps)
        done, code = followed(rt)
    assert code == 1 and done.state == rc.FAILED and why in done.lines[-1] and why in rt.alarms[rc_follow.ALARM]
    assert stored(rt)["state"] == rc.FAILED and why in stored(rt)["why"]


def test_a_plain_candidate_is_followed_to_its_publication_also_under_the_number_core_gave_it(rt, gh, monkeypatch):
    request(rt, version="0.9.100")
    gh.on("git/matching-refs/tags/v", "refs/tags/v0.9.99\nrefs/tags/v0.9.99rc33\nrefs/tags/v0.9.101\nrefs/tags/v0.9.101.dev3\n")
    with using(rt):
        on_github(gh, monkeypatch, [{"cut": GREEN}, {"tag": "v0.9.101", "tagged": True, "release": PUBLIC}])
        gh.on("git/ref/tags/v0.9.101", {"ref": "x"})
        gh.on("releases/tags/", PUBLIC)
        done, code = followed(rt)
        assert rc_follow.numbered(rc.tags(Gh(gh, repo=REPO), REPO)[0], "0.9.99rc3") == "0.9.99rc33"  # never a plain number for a request of an rc
    assert code == 0 and done.version == "0.9.101" and stored(rt)["state"] == rc.PUBLISHED
    assert TestflightStep.made[0].calls == [("start", "0.9.101", STAMP), ("published", "0.9.101")]


def test_the_number_core_gave_the_candidate_is_followed(rt, gh, monkeypatch):
    request(rt)
    gh.on("git/matching-refs/tags/v", "refs/tags/v0.9.99rc16\nrefs/tags/v0.9.99rc18\n")
    with using(rt):
        on_github(gh, monkeypatch, [{"cut": GREEN}, {"tag": "v0.9.99rc18", "tagged": True, "release": PUBLIC}])
        gh.on("git/ref/tags/v0.9.99rc18", {"ref": "x"})
        gh.on("releases/tags/", PUBLIC)
        done, code = followed(rt)
    assert code == 0 and done.version == "0.9.99rc18" and stored(rt)["version"] == "0.9.99rc18" and stored(rt)["state"] == rc.PUBLISHED


def test_one_process_follows_a_version_and_the_tick_starts_a_stopped_one_again(rt, gh):
    store = rt.providers.store
    with using(rt):
        assert not rc_follow.resume(None) and not rc_follow.resume(store) and followed(rt)[0].lines == ["no open request"]
        request(rt, rc.TAGGED)
        assert rc_follow.resume(store) and rt.started == [1]
        with store.lock(rc_follow.lock_name(VERSION)):
            assert not rc_follow.resume(store) and rt.started == [1]
            done, code = followed(rt)
            assert code == 75 and "another process" in done.lines[-1]
        assert followed(rt, "0.9.99rc1")[0].lines == ["no open request for 0.9.99rc1"]
        request(rt, rc.FAILED)
        assert not rc_follow.resume(store)


def test_the_follower_waits_out_a_dispatch_that_holds_the_request_lock(rt, monkeypatch):
    request(rt)
    store = rt.providers.store
    with using(rt):
        clock, held = rt.providers.clock, store.lock(rc.REQUEST_KIND)
        held.__enter__()
        monkeypatch.setattr(clock, "sleep", lambda seconds: held.__exit__(None, None, None))
        rc_follow.mark(store, VERSION, state=rc.TAGGED)
        assert stored(rt)["state"] == rc.TAGGED
        rc_follow.mark(store, "0.9.99rc99", state=rc.FAILED)  # no such request: nothing changes
        assert stored(rt)["state"] == rc.TAGGED
        with store.lock(rc.REQUEST_KIND), pytest.raises(release_rc.Busy):
            monkeypatch.setattr(rc_follow, "LOCK_SECONDS", 0)
            rc_follow.mark(store, VERSION, state=rc.FAILED)


def test_the_detached_follower_is_this_interpreter(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("steuermaschine.background.spawn_detached", lambda argv, env, cwd, log: calls.append((argv, log)) or 1)
    monkeypatch.setattr(rc_follow.statedir, "path", lambda name: tmp_path / name)
    rc_follow.start()
    assert calls[0][0][1:] == ["-m", "steuermaschine.app", "release", "rc-follow"] and calls[0][1] == tmp_path / "rc-follow.log"


# ----------------------------------------------------------------------------- sm release build
def test_a_dispatched_cut_is_open_followed_and_holds_the_next_one_until_its_tag(rt, gh):
    ready(gh)
    out = invoke(rt, ["release", "build"])
    assert out.exit_code == 0 and stored(rt)["state"] == rc.CUTTING and rt.started == [1] and "sm release rc-follow" in out.stdout
    out = invoke(rt, ["release", "build"])
    assert out.exit_code == 75 and "has no tag yet" in out.stdout + out.stderr and len([c for c in gh.calls if c[1:3] == ["workflow", "run"]]) == 1
    rows = rt.providers.store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)
    rows["requests"][0]["state"] = rc.TAGGED  # published from its tag: the next one may be cut beside it
    rt.providers.store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, rows)
    assert invoke(rt, ["release", "build"]).exit_code == 0 and rt.started == [1, 1]


@pytest.mark.parametrize(("state", "tagged", "alarmed"), [(rc.NOTHING, False, True), (rc.FAILED, False, True), (rc.FAILED, True, False), (rc.PUBLISHED, True, False)])
def test_a_tag_with_the_number_of_a_request_that_never_got_one_is_alarmed(rt, gh, state, tagged, alarmed):
    """After a quiet "nothing" its number is simply the next one: whoever holds the key could use it unseen."""
    assert unasked(rt, gh, ["v0.9.99rc16"]) == []
    request(rt, state, **({"tagged": True} if tagged else {}))
    assert bool(unasked(rt, gh, ["v0.9.99rc16", TAG])) is alarmed and (f"{rc_follow.UNASKED}:{TAG}" in rt.alarms) is alarmed


def test_without_readable_tags_nothing_is_dispatched(rt, gh):
    """A request without a version could never be followed: every start of its follower crashed."""
    ready(gh)
    gh.on("git/matching-refs/tags/v", 502)
    out = invoke(rt, ["release", "build"])
    assert out.exit_code == 75 and "nothing dispatched" in out.stdout + out.stderr and rt.started == []
    assert not [c for c in gh.calls if c[1:3] == ["workflow", "run"]]


def test_a_follower_that_cannot_start_is_said_and_left_to_the_tick(rt, gh, monkeypatch):
    ready(gh)
    monkeypatch.setattr(rc_follow, "start", lambda: (_ for _ in ()).throw(OSError("no fork")))
    out = invoke(rt, ["release", "build"])
    assert out.exit_code == 0 and "the queue tick starts it" in out.stdout and stored(rt)["state"] == rc.CUTTING


@pytest.mark.parametrize(("ruleset", "change", "missing"), [
    (1, {"rules": [{"type": "creation"}]}, "ruleset refs/heads/release/v*rc*"),
    (2, {"rules": [{"type": "creation"}]}, "ruleset refs/tags/v*rc*"),
    (3, {"rules": []}, "ruleset refs/tags/v*"),
    (2, {"conditions": {"ref_name": {"include": [rc.RC_TAGS], "exclude": ["refs/tags/v0*"]}}}, "ruleset refs/tags/v*rc*, environment macos-developer-id admits tag v*rc*"),
])
def test_a_ruleset_without_every_rule_or_with_an_exclude_is_missing(rt, gh, ruleset, change, missing):
    ready(gh)
    full = {1: (rc.RELEASE_BRANCHES, ("creation", "update", "deletion", "non_fast_forward")), 2: (rc.RC_TAGS, ("creation", "deletion")), 3: (rc.TAGS, ("update",))}
    pattern, rules = full[ruleset]
    gh.on(f"repos/{REPO}/rulesets/{ruleset}", {"conditions": {"ref_name": {"include": [pattern], "exclude": []}}, "rules": [{"type": r} for r in rules], **change})
    out = invoke(rt, ["--format", "json", "release", "build", "--dry-run"])
    assert out.exit_code == 75 and [c["name"] for c in json.loads(out.stdout)["checks"] if c["state"] == rc.MISSING] == missing.split(", ")


@pytest.mark.parametrize("names", [["v*"], ["v*", "v*rc*"], []])
def test_the_signing_environment_admits_candidate_tags_and_no_wider_pattern(rt, gh, names):
    ready(gh)
    gh.on("deployment-branch-policies", {"branch_policies": [{"name": "main", "type": "branch"}, *({"name": n, "type": "tag"} for n in names)]})
    out = invoke(rt, ["--format", "json", "release", "build", "--dry-run"])
    assert out.exit_code == 75 and [c["name"] for c in json.loads(out.stdout)["checks"] if c["state"] == rc.MISSING] == ["environment macos-developer-id admits tag v*rc*"]


# ----------------------------------------------------------------------------- the timer and the old path
@pytest.fixture
def branch(monkeypatch):
    monkeypatch.setenv("SM_HEINZEL__RC_PATH", "branch")
    monkeypatch.setenv("SM_HEINZEL__RC_TIMER", "live")


def facts(gh, store, runs, path="branch", channels="rc", **more):
    facts_for(gh, runs, **more)
    gh.on(f"repos/{REPO}/commits/main", {"sha": SHA})
    gh.on("actions/variables/RELEASE_CHANNELS", {"value": channels})
    return rc_timer.gather(Gh(gh, repo=REPO), store, REPO, "ci.yml", {}, 1.0, path)


def test_the_branch_path_cuts_mains_tip_while_its_lanes_still_run(rt, gh, monkeypatch):
    monkeypatch.setattr(rc_timer, "local_state", lambda store: ("", "", "the previous build 0.9.99rc3 stopped unfinished"))
    pending = [run(5, SHA, None, status="in_progress")]
    found = facts(gh, rt.providers.store, pending)
    assert rc_timer.decide("live", found)[::2] == ("would-cut", "0.9.99rc4") and found.sha == SHA
    assert rc_timer.decide("live", facts(gh, rt.providers.store, [run(5, SHA, "failure")]))[1].startswith("main is red")
    monkeypatch.setattr(rc_timer, "local_state", lambda store: ("", "", ""))
    assert "is green in the push run" in rc_timer.decide("live", facts(gh, rt.providers.store, [run(5, SHA, None, status="in_progress"), lane(6, SHA, None, "in_progress")], "main"))[1]
    gh.on(f"repos/{REPO}/commits/main", 500)
    assert "fails closed" in rc_timer.decide("live", rc_timer.gather(Gh(gh, repo=REPO), rt.providers.store, REPO, "ci.yml", {}, 1.0, "branch"))[1]


def test_with_beta_the_timer_would_cut_the_next_plain_number_and_never_on_the_older_path(rt, gh, monkeypatch):
    monkeypatch.setattr(rc_timer, "local_state", lambda store: ("", "", ""))
    runs, tags = [run(5, SHA), lane(6, SHA)], ("v0.9.99rc33", "v0.9.99", "v0.9.100", "v0.9.103.dev7")
    gh.on("git/matching-refs/heads/release/v", "refs/heads/release/v0.9.100\nrefs/heads/release/v0.9.101\n")  # 0.9.101: a cut that stopped after its branch
    assert rc_timer.decide("live", facts(gh, None, runs, channels="beta", tags=tags))[::2] == ("would-cut", "0.9.102")
    assert rc_timer.decide("live", facts(gh, None, runs, "main", channels="beta", tags=tags))[2] == "0.9.101rc1"  # that path knows no plain candidates
    assert "no final release yet" in rc_timer.decide("live", facts(gh, None, runs, channels="beta", tags=("v0.9.98", "v0.9.99rc33")))[1]
    gh.on("git/matching-refs/heads/release/v", 502)
    assert "release branches could not be read" in rc_timer.decide("live", facts(gh, None, runs, channels="beta", tags=tags))[1]
    facts(gh, None, runs, tags=tags)
    gh.on("actions/variables/RELEASE_CHANNELS", 502)
    assert "how Core numbers a candidate" in rc_timer.decide("live", rc_timer.gather(Gh(gh, repo=REPO), None, REPO, "ci.yml", {}, 1.0, "branch"))[1]


def test_the_timer_starts_no_drive_of_a_release():
    assert rc_timer.drive_argv("0.9.101", "", "branch")[-1] == "build" and rc_timer.cuttable("0.9.99rc1", "main")
    for version, path in (("0.9.101", "main"), ("0.9.101.dev1", "branch"), ("patch", "branch")):
        with pytest.raises(ValueError, match="never cuts a release"):
            rc_timer.drive_argv(version, "", path)


def test_a_cut_without_a_tag_and_a_failed_one_hold_the_timer_a_tagged_one_does_not(rt, gh, monkeypatch, tmp_path):
    from steuermaschine_heinzel.native.queue_lib import hzlib

    store, runs = rt.providers.store, [run(3, SHA), lane(4, SHA)]
    monkeypatch.setattr(hzlib, "merge_frozen", lambda: False)
    request(rt)
    assert "has no tag yet" in rc_timer.decide("live", facts(gh, store, runs))[1]
    monkeypatch.setattr(rc_timer, "read_main", lambda *a: ("", SHA, ""))
    assert rc_timer.decide("live", facts(gh, store, runs, "main"))[0] == "would-cut"  # back on the old path it holds nothing
    request(rt, rc.TAGGED)
    assert rc_timer.decide("live", facts(gh, store, runs))[0] == "would-cut"
    request(rt, rc.FAILED, ended=100.0, why="boom")
    assert f"(boom): sm alarm ack {rc_follow.ALARM}" in rc_timer.decide("live", facts(gh, store, runs))[1]
    store.save("alarms", "acks", {rc_follow.ALARM: 101.0})
    assert rc_timer.decide("live", facts(gh, store, runs))[0] == "would-cut"


def test_the_live_timer_starts_the_cut_instead_of_the_drive_and_wakes_a_stopped_follower(branch, tmp_path, monkeypatch, gh):
    from steuermaschine_heinzel.native.queue_lib import overrides

    rt, spawned, logs, started = make(tmp_path, monkeypatch, gh), [], [], []
    assert rt.settings["rc_path"] == "branch"
    monkeypatch.setattr(rc_timer.statedir, "path", lambda name: tmp_path / name)
    monkeypatch.setattr(rc_timer, "local_state", lambda store: ("", "", ""))
    monkeypatch.setattr(rc_timer, "spawn", lambda argv, log: spawned.append(argv) or 4242)
    monkeypatch.setattr(rc_timer, "proc_start", lambda pid: "")
    monkeypatch.setattr(overrides, "auto_audit", lambda action, **fields: None)
    monkeypatch.setattr(rc_follow, "start", lambda: started.append(1))
    monkeypatch.setattr("os.getloadavg", lambda: (1.0, 1.0, 1.0))
    request(rt, rc.TAGGED)
    facts(gh, None, [run(3, SHA), lane(4, SHA)])
    with using(rt):
        got = rc_timer.slot(rt, NOW, {}, "ci.yml", logs.append, lambda line: None)
        assert got.action == "cut" and spawned[0][-3:] == ["steuermaschine.app", "release", "build"] and started == [1]
        assert "on its release branch" in got.line() and logs[0].startswith("rc follow: started again")
        monkeypatch.setattr(rc_follow, "start", lambda: (_ for _ in ()).throw(OSError("no fork")))
        rc_timer.slot(rt, NOW, {}, "ci.yml", logs.append, lambda line: None)
        assert "rc follow did not start" in logs[-1]
        again = rc_timer.rerun(rt, {"version": "0.9.99rc4", "count": 1}, NOW, load=1.0)
        assert again.path == "branch"


@pytest.mark.parametrize(("version", "value", "refused"), [("0.9.100", "beta", True), ("patch", "beta", True), ("0.9.100", "rc", False), ("0.9.99", "beta", False)])
def test_with_beta_a_new_version_is_no_longer_cut_from_main(branch, tmp_path, monkeypatch, gh, version, value, refused):
    rt = make(tmp_path, monkeypatch, gh)
    monkeypatch.setattr(release_drive.statedir, "path", lambda name: tmp_path / name)
    gh.on("actions/variables/RELEASE_CHANNELS", {"value": value})
    (tmp_path / "release").mkdir()
    (tmp_path / "release" / "v0.9.99.json").write_text("{}")  # under way on the older path: it goes on
    w = SimpleNamespace(gh=Gh(gh, repo=REPO), repo=REPO)
    with using(rt):
        assert bool(release_drive.candidates_only(version, "", w)) is refused
        assert release_drive.candidates_only(version, version if version != "patch" else "0.9.99", w) == "" and release_drive.candidates_only("0.9.99rc1", "", w) == ""
        gh.on("actions/variables/RELEASE_CHANNELS", 502)
        with pytest.raises(Wait, match="may be cut from main"):
            release_drive.candidates_only("0.9.100", "", w)


def test_the_old_drive_refuses_a_new_candidate_on_the_branch_path_and_resumes_one_it_started(branch, tmp_path, monkeypatch, gh):
    rt = make(tmp_path, monkeypatch, gh)
    monkeypatch.setattr(release_drive.statedir, "path", lambda name: tmp_path / name)
    monkeypatch.setattr("steuermaschine_heinzel.native.driver.require", lambda name: None)
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(now=lambda: 0.0, repo=REPO, gh_json=lambda *a: []))
    monkeypatch.setattr(release_drive, "release_history", lambda *a: [])
    with using(rt):
        with pytest.raises(Refuse, match="cut on their release branch now"):
            release_drive.release_drive(version="0.9.99rc4")
        (tmp_path / "release").mkdir()
        (tmp_path / "release" / "v0.9.99rc4.json").write_text("{}")
        assert not release_drive.rc_on_branch("0.9.99rc4") and release_drive.rc_on_branch("0.9.99rc5")
    monkeypatch.setenv("SM_HEINZEL__RC_PATH", "main")
    with using(make(tmp_path, monkeypatch, gh)):
        assert not release_drive.rc_on_branch("0.9.99rc5")
