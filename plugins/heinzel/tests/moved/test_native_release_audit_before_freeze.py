"""New, not moved: the checks of a cut that need no frozen main run before the freeze (RC17, 20 Dec: the combine notes
audit stopped after release.sh with main frozen for over an hour). A release candidate that stops after its freeze and
before anything is pushed lifts that freeze; a final keeps it. A local release branch left by a stopped cut is kept
under a dated name and the next cut goes on; a pushed branch is never touched. Real git repositories throughout."""

import subprocess
from pathlib import Path

import pytest
from moved_support import through_sm

from steuermaschine import fetching

RELEASE = "hz-" + "release"
A = "a" * 40


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """origin (bare) with main = v0.9.16 plus one combine whose body names member #12; the release checkout clones it."""
    for name, value in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@example.invalid"), ("GIT_COMMITTER_NAME", "t"),
                        ("GIT_COMMITTER_EMAIL", "t@example.invalid"), ("GIT_CONFIG_NOSYSTEM", "1")):
        monkeypatch.setenv(name, value)
    origin, seed, work = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "release-work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / "CHANGELOG.md").write_text("## v0.9.16\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "chore(release): v0.9.16")
    git(seed, "tag", "v0.9.16")
    git(seed, "commit", "-q", "--allow-empty", "-m", "feat: combine of 2 (#20)", "-m", "Combines #12 feat: one")
    git(seed, "push", "-q", str(origin), "main", "v0.9.16")
    git(tmp_path, "clone", "-q", str(origin), str(work))
    monkeypatch.setenv("HZ_RELEASE_DIR", str(work))
    return seed, origin, work


def wire(rel, monkeypatch, notes, runs=None, tag="v0.9.17rc1"):
    """release.sh as a fake that cuts the branch with `notes[0]` as the newest changelog section; the scope check
    returns the head (its own tests pin it); the exact-queue producer record is not this test's subject."""
    from steuermaschine_heinzel.native.release_lib import exact_queue

    def release_sh(work, bump, intro):
        git(work, "switch", "-q", "-c", f"release/{tag}")
        (work_path := Path(work) / "CHANGELOG.md").write_text(f"## {tag}\n{notes[0]}\n## v0.9.16\n")
        git(work, "commit", "-q", "-am", f"chore(release): {tag}")
        if runs is not None:
            runs.append(work_path)
        return subprocess.CompletedProcess([], 0, f"{tag}\n", "")

    monkeypatch.setattr(rel, "run_release_script", release_sh)
    monkeypatch.setattr(rel, "verify_release_pr_scope", lambda work, tag: git(work, "rev-parse", "HEAD"))
    monkeypatch.setattr(exact_queue, "record_source_producer", lambda head, version: None)
    monkeypatch.setattr(rel, "has_tag", lambda repo, tag: False)
    monkeypatch.setattr(rel, "release_pr", lambda tag: None)


def driven(rel, monkeypatch, version, order, open_release_pr):
    """release_core with main green and still at its tip; every freeze read records whether a freeze is held."""
    freeze = rel.paths()[0]

    def frozen():
        return freeze.exists() or (bool(rel.state().get("freeze_token")) and rel.snapshot_hold_path().exists())

    monkeypatch.setattr(rel, "next_version", lambda request: (version, "patch"))
    monkeypatch.setattr(rel, "require_fresh_prices", lambda: None)
    monkeypatch.setattr(rel, "disarm_core_auto_merge", lambda: order.append(("disarm", frozen())))
    monkeypatch.setattr(rel, "green_tip", lambda: A)
    monkeypatch.setattr(rel, "main_tip_sha", lambda: A)
    monkeypatch.setattr(rel, "main_tip_green", lambda tip=None: True)
    monkeypatch.setattr(rel.hzlib, "sleep", lambda seconds: None)
    monkeypatch.setattr(rel.wire, "hint_release", lambda: None)
    monkeypatch.setattr(rel, "open_release_pr", open_release_pr)
    return frozen


def test_a_notes_audit_failure_stops_the_cut_with_no_freeze_taken(tool, home, repos, monkeypatch):
    rel = tool(RELEASE)
    rel.precut_release_pr = rel.real_precut_release_pr
    wire(rel, monkeypatch, ["- feat: combine of 2 (#20)"])  # member #12 is missing from the notes
    order = []
    frozen = driven(rel, monkeypatch, "0.9.17rc1", order, lambda *a: order.append(("open", frozen())))
    took = []
    monkeypatch.setattr(rel, "freeze_on_green_tip", lambda *a: took.append(True))
    with pytest.raises(rel.Stop, match="release notes drop combine members #12"):
        rel.release_core("0.9.17rc1", "Intro", 60)
    assert not took and not order and not frozen(), "the audit stops with main open: no freeze was ever taken"
    assert git(repos[2], "rev-parse", "refs/heads/release/v0.9.17rc1"), "the stopped cut's branch is preserved"


def test_a_final_runs_the_same_checks_before_its_freeze(tool, home, repos, monkeypatch):
    rel = tool(RELEASE)
    rel.precut_release_pr = rel.real_precut_release_pr
    wire(rel, monkeypatch, ["- feat: combine of 2 (#20)"], tag="v0.9.17")
    order = []
    frozen = driven(rel, monkeypatch, "0.9.17", order, lambda *a: None)
    with pytest.raises(rel.Stop, match="combine members #12"):
        rel.release_core("0.9.17", "Intro", 60)
    assert not frozen() and not order


@pytest.mark.parametrize("owned", [False, True])
def test_an_rc_stop_after_the_freeze_lifts_it_when_nothing_was_pushed(tool, home, repos, monkeypatch, owned):
    rel = tool(RELEASE)
    order, said = [], []
    monkeypatch.setattr(rel, "has_tag", lambda repo, tag: False)
    monkeypatch.setattr(rel, "release_pr", lambda tag: None)
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a, **k: (0, "[]"))
    monkeypatch.setattr(rel.hzlib, "say", said.append)

    def stop(*_):
        order.append(("open", frozen()))
        raise rel.Stop("release notes drop combine members #12")

    frozen = driven(rel, monkeypatch, "0.9.17rc1", order, stop)
    with pytest.raises(rel.Stop, match="combine members #12"):
        rel.release_core("0.9.17rc1", "Intro", 60, snapshot_acceptance=owned)
    assert ("open", True) in order, "the stop came after the freeze was taken"
    assert not frozen(), "the release candidate's own freeze is lifted"
    assert any(line.startswith("note: merge freeze lifted: v0.9.17rc1 stopped before any release branch") for line in said)


def test_an_rc_stop_does_not_claim_a_lift_for_a_freeze_it_never_took(tool, home, repos, monkeypatch):
    rel = tool(RELEASE)
    order, said = [], []
    monkeypatch.setattr(rel, "has_tag", lambda repo, tag: False)
    monkeypatch.setattr(rel, "release_pr", lambda tag: None)
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a, **k: (0, "[]"))
    monkeypatch.setattr(rel.hzlib, "say", said.append)

    def stop(*_):
        raise rel.Stop("release notes drop combine members #12")

    frozen = driven(rel, monkeypatch, "0.9.17rc1", order, stop)
    rel.paths()[0].parent.mkdir(parents=True, exist_ok=True)
    rel.paths()[0].touch()  # a sentinel left by an earlier run or another owner
    with pytest.raises(rel.Stop, match="combine members #12"):
        rel.release_core("0.9.17rc1", "Intro", 60)
    assert frozen(), "a sentinel this run did not create stays"
    assert not any("merge freeze lifted" in line for line in said)
    assert any("merge freeze was not taken by this run and stays" in line for line in said)


@pytest.mark.parametrize("pushed", ["branch", "tag", "pr", "unknown", "pr-unreadable"])
def test_an_rc_stop_keeps_the_freeze_once_a_branch_pr_or_tag_is_pushed(tool, home, repos, monkeypatch, pushed):
    rel = tool(RELEASE)
    seed, origin, _ = repos
    if pushed == "branch":
        git(seed, "push", "-q", str(origin), "main:refs/heads/release/v0.9.17rc1")
    elif pushed == "unknown":
        git(repos[2], "remote", "set-url", "origin", str(origin) + "-gone")
    stopped = []  # the drive's own reads see nothing; the reads after the stop see what was pushed
    monkeypatch.setattr(rel, "has_tag", lambda repo, tag: bool(stopped) and pushed == "tag")
    monkeypatch.setattr(rel, "release_pr", lambda tag: {"number": 7, "state": "OPEN"} if stopped and pushed == "pr" else None)
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a, **k: (1, "") if stopped and pushed == "pr-unreadable" else (0, "[]"))
    said, order = [], []
    monkeypatch.setattr(rel.hzlib, "say", said.append)

    def stop(*_):
        stopped.append(True)
        raise rel.Stop("release PR creation failed; pushed branch is preserved")

    frozen = driven(rel, monkeypatch, "0.9.17rc1", order, stop)
    with pytest.raises(rel.Stop, match="PR creation failed"):
        rel.release_core("0.9.17rc1", "Intro", 60)
    assert frozen(), "the candidate's base must not move once anything is on GitHub"
    assert any(line.startswith("note: merge freeze kept: release/v0.9.17rc1") for line in said)


def silent_after_the_freeze(rel, monkeypatch, version):
    """release_core up to the release PR, where GitHub does not answer any more."""
    monkeypatch.setattr(rel, "has_tag", lambda repo, tag: False)
    monkeypatch.setattr(rel, "release_pr", lambda tag: None)
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a, **k: (0, "[]"))
    monkeypatch.setattr(rel.wire, "run", subprocess.run)

    def stop(*_):
        order.append(frozen())
        raise rel.NoAnswer("GitHub did not answer")

    order = []
    frozen = driven(rel, monkeypatch, version, order, stop)
    monkeypatch.setattr(rel, "disarm_core_auto_merge", lambda: None)
    monkeypatch.setattr(rel, "main_candidate_gate", lambda version: True)
    return order


@pytest.mark.parametrize("verb", ["drive", "resume"])  # each writes one note, under the name that was typed
@pytest.mark.parametrize(("version", "flags", "before"), [
    ("0.9.17", [], ""), ("0.9.17", ["--candidate-gate"], ""), ("0.9.17rc1", ["--candidate-gate"], ""),
    ("0.9.17rc1", [], "its own hold"), ("0.9.17rc1", [], "the hold of another"), ("0.9.17rc1", [], "GitHub stays silent")])
def test_a_release_without_an_answer_is_told_when_it_leaves_main_frozen(tool, home, repos, monkeypatch, version, flags, before, verb):
    """Review B1: 75 is "the same command later". It writes no gap note and raises no ALERT, so nobody would hear of the frozen main."""
    rel = tool(RELEASE)
    order = silent_after_the_freeze(rel, monkeypatch, version)
    if before == "its own hold":
        rel.remember(version=version)
        rel.acquire_snapshot_freeze(version)
    elif before == "the hold of another":
        rel.paths()[0].parent.mkdir(parents=True, exist_ok=True)
        rel.paths()[0].touch()
    elif before:
        monkeypatch.setattr(rel.wire, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 128, "", "fatal: the remote end hung up"))
        monkeypatch.setattr(fetching, "PAUSE", 0)
    code, notes = through_sm(rel, monkeypatch, home, version, "--intro", "Intro", *flags, verb=verb)
    assert (code, order, rel.hzlib.merge_frozen()) == (1, [True], True)
    assert notes == [f"sm gap: `sm release {verb} {version}` exited 1: GitHub did not answer. Run the same command again to continue; freeze state is preserved."]


@pytest.mark.parametrize("verb", ["drive", "resume"])
def test_a_candidate_without_an_answer_ends_with_75_when_main_is_open_again(tool, home, repos, monkeypatch, verb):
    rel = tool(RELEASE)
    order = silent_after_the_freeze(rel, monkeypatch, "0.9.17rc1")
    assert through_sm(rel, monkeypatch, home, "0.9.17rc1", "--intro", "Intro", verb=verb) == (75, [])
    assert order == [True] and not rel.hzlib.merge_frozen()


def test_a_cut_ends_when_main_cannot_be_fetched(tool, home, repos, monkeypatch):
    rel = tool(RELEASE)
    seed, origin, work = repos
    runs, limits, plain = [], [], rel.wire.run
    wire(rel, monkeypatch, ["- feat: one (#12)"], runs)
    old = git(work, "rev-parse", "main")
    git(seed, "commit", "-q", "--allow-empty", "-m", "fix: two (#21)")
    git(seed, "tag", "app-v1")
    git(seed, "push", "-q", str(origin), "main", "app-v1")

    def hangs(argv, *args, **options):
        if argv[3:4] == ["fetch"]:
            limits.append(options["timeout"])
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        return plain(argv, *args, **options)

    monkeypatch.setattr(fetching, "PAUSE", 0)
    monkeypatch.setattr(rel.wire, "run", hangs)
    with pytest.raises(rel.NoAnswer, match=r"preparation failed \(git fetch\); nothing was cut: GitHub did not answer, asked 3 times"):
        rel.cut_release_branch(str(work), "v0.9.17rc1", "patch", "Intro")
    assert limits == [40, 40, 300] and not runs and not rel.cut_record("v0.9.17rc1").exists()
    assert git(work, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads") == f"main {old}"
    monkeypatch.setattr(rel.wire, "run", plain)
    rel.cut_release_branch(str(work), "v0.9.17rc1", "patch", "Intro")
    assert runs and git(work, "rev-parse", "main", "app-v1").split() == [git(seed, "rev-parse", "main")] * 2, "main and its tags, as `git pull` brought them"


ASKED = "error: git fetch failed, asked 3 times: {}; nothing was changed, run the same command later\n"
SILENT, LOCKED = ASKED.format("timed out after 300 s"), ASKED.format("error: cannot lock ref 'refs/tags/v0.9.16': Unable to create '/c/.git/refs/tags/v0.9.16.lock': File exists.")


@pytest.mark.parametrize(("code", "err", "held", "ends"), [
    (75, f"sm gate: acquired after 0s\n{SILENT}", False, 75), (75, SILENT, True, 1),  # the freeze of another command stands: that has to be heard
    (75, ASKED.format("Connection to github.com closed by remote host."), False, 75), (75, ASKED.format("client_loop: send disconnect: Broken pipe"), False, 75),
    (75, LOCKED, False, 1), (75, f"sm gate: timed out\n{LOCKED}", False, 1),  # it stays until somebody removes the lock
    (75, "sm gate: no slot\n", False, 1), (1, SILENT, False, 1)])
def test_a_release_script_without_an_answer_ends_with_75_only_when_main_is_open(tool, home, repos, monkeypatch, code, err, held, ends):
    """Core's release.sh fetches the tags before it changes anything, and gives up with 75."""
    rel = tool(RELEASE)
    rel.precut_release_pr = rel.real_precut_release_pr
    wire(rel, monkeypatch, ["- feat: one (#12)"], tag="v0.9.17")
    driven(rel, monkeypatch, "0.9.17", [], lambda *a: pytest.fail("a PR of nothing"))
    monkeypatch.setattr(rel.wire, "run", subprocess.run)
    monkeypatch.setattr(rel, "run_release_script", lambda work, bump, intro: subprocess.CompletedProcess([], code, "", err))
    if held:
        rel.paths()[0].parent.mkdir(parents=True, exist_ok=True)
        rel.paths()[0].touch()
    done, notes = through_sm(rel, monkeypatch, home, "0.9.17", "--intro", "Intro")
    assert (done, rel.hzlib.merge_frozen(), len(notes)) == (ends, held, ends == 1)
    assert git(repos[2], "for-each-ref", "--format=%(refname:short)", "refs/heads") == "main"
    if notes:  # any other failure can have left a branch
        said = next((line for line in err.splitlines() if line.startswith("error: ")), "").removeprefix("error: ")
        assert (f"nothing was cut: {said}" if code == 75 and said else "local branch and files were preserved") in notes[0]


def test_a_cut_ends_when_main_of_the_checkout_went_its_own_way(tool, home, repos, monkeypatch):
    rel = tool(RELEASE)
    seed, origin, work = repos
    runs = []
    wire(rel, monkeypatch, ["- feat: one (#12)"], runs)
    git(work, "commit", "-q", "--allow-empty", "-m", "fix: here")
    git(seed, "commit", "-q", "--allow-empty", "-m", "fix: there (#21)")
    git(seed, "push", "-q", str(origin), "main")
    with pytest.raises(rel.Stop, match=r"preparation failed \(git merge\); nothing was cut: .*fast-forward") as stopped:
        rel.cut_release_branch(str(work), "v0.9.17rc1", "patch", "Intro")
    assert stopped.value.code == 1 and not runs


def test_a_final_stop_after_the_freeze_keeps_it(tool, home, repos, monkeypatch):
    """Mutation guard: a final that took the release candidate's lift would open main after a post-freeze stop."""
    rel = tool(RELEASE)
    monkeypatch.setattr(rel, "has_tag", lambda repo, tag: False)
    monkeypatch.setattr(rel, "release_pr", lambda tag: None)
    said, order = [], []
    monkeypatch.setattr(rel.hzlib, "say", said.append)
    lifts = []
    monkeypatch.setattr(rel, "lift_unpushed_rc_freeze", lambda *a: lifts.append(a))

    def stop(*_):
        order.append(("open", frozen()))
        raise rel.Stop("release notes drop combine members #12")

    frozen = driven(rel, monkeypatch, "0.9.17", order, stop)
    with pytest.raises(rel.Stop, match="combine members #12"):
        rel.release_core("0.9.17", "Intro", 60)
    assert order == [("disarm", True), ("open", True)]
    assert frozen() and not lifts, "a final keeps its freeze on any stop, as before"
    assert not any("merge freeze lifted" in line for line in said)


def test_a_stale_unpushed_branch_of_a_stopped_cut_is_kept_and_the_cut_goes_on(tool, home, repos, monkeypatch):
    rel = tool(RELEASE)
    work = repos[2]
    notes = ["- feat: combine of 2 (#20)"]
    wire(rel, monkeypatch, notes)
    with pytest.raises(rel.Stop, match="combine members #12"):
        rel.cut_release_branch(str(work), "v0.9.17rc1", "patch", "Intro")
    stale = git(work, "rev-parse", "refs/heads/release/v0.9.17rc1")
    notes[0] = "- feat: one (#12)"  # the combine body is fixed; the next cut runs
    head = rel.cut_release_branch(str(work), "v0.9.17rc1", "patch", "Intro")
    kept = git(work, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/release/v0.9.17rc1-stopped-*")
    name, sha = kept.split()
    assert sha == stale and name.startswith("release/v0.9.17rc1-stopped-2"), "the stopped cut's branch is kept, dated"
    assert head == git(work, "rev-parse", "refs/heads/release/v0.9.17rc1") != stale
    assert git(work, "ls-remote", "--heads", "origin", "refs/heads/release/*") == "", "nothing was pushed"


@pytest.mark.parametrize("case", ["pushed", "not-recorded", "foreign-head"])
def test_a_branch_the_stopped_cut_cannot_be_proved_to_own_still_stops(tool, home, repos, monkeypatch, case):
    rel = tool(RELEASE)
    seed, origin, work = repos
    notes = ["- feat: combine of 2 (#20)"]
    wire(rel, monkeypatch, notes)
    with pytest.raises(rel.Stop, match="combine members #12"):
        rel.cut_release_branch(str(work), "v0.9.17rc1", "patch", "Intro")
    if case == "pushed":
        git(work, "push", "-q", "origin", "release/v0.9.17rc1")
    elif case == "not-recorded":
        rel.cut_record("v0.9.17rc1").unlink()
    else:
        git(work, "switch", "-q", "main")
        git(work, "branch", "-f", "release/v0.9.17rc1", "HEAD~1")
    before = git(work, "for-each-ref", "--format=%(refname) %(objectname)")
    remote = git(work, "ls-remote", "--heads", "origin")
    notes[0] = "- feat: one (#12)"
    with pytest.raises(rel.Stop, match="already exists; it was preserved"):
        rel.cut_release_branch(str(work), "v0.9.17rc1", "patch", "Intro")
    assert git(work, "for-each-ref", "--format=%(refname) %(objectname)") == before
    assert git(work, "ls-remote", "--heads", "origin") == remote


def test_the_pre_freeze_cut_is_reused_while_main_holds_and_cut_again_when_it_moved(tool, home, repos, monkeypatch):
    rel = tool(RELEASE)
    seed, origin, work = repos
    runs = []
    wire(rel, monkeypatch, ["- feat: one (#12)"], runs)
    rel.real_precut_release_pr("v0.9.17rc1", "patch", "Intro")
    head = git(work, "rev-parse", "HEAD")
    assert rel.prepare_release_pr(str(work), "v0.9.17rc1", "patch", "Intro") == head and len(runs) == 1
    git(work, "switch", "-q", "main")
    git(work, "branch", "-D", "-q", "release/v0.9.17rc1")
    rel.real_precut_release_pr("v0.9.17rc1", "patch", "Intro")
    early = git(work, "rev-parse", "HEAD")
    git(seed, "commit", "-q", "--allow-empty", "-m", "fix: later")
    git(seed, "push", "-q", str(origin), "main")  # main moved between the pre-freeze cut and the freeze
    head = rel.prepare_release_pr(str(work), "v0.9.17rc1", "patch", "Intro")
    assert len(runs) == 3 and head != early
    assert git(work, "rev-parse", "HEAD~1") == git(seed, "rev-parse", "HEAD"), "cut again on the moved main"
    assert git(work, "for-each-ref", "--format=%(objectname)", "refs/heads/release/v0.9.17rc1-stopped-*") == early
