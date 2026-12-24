"""bin/release_ci.py: the CI release gate, the draft resume point, the PyPI match and the Mini follower. GitHub, PyPI and uv
are faked; git is a real repository; the switch runs the real bin/promote_lib.sh."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
spec = importlib.util.spec_from_file_location("release_ci", BIN / "release_ci.py")
assert spec and spec.loader
rc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rc)

@pytest.fixture(autouse=True)
def quiet_release_host(tmp_path, monkeypatch):
    """No test sees this machine's release runner: an empty project state directory of its own and no release driver
    in the process list (a release running on the test host must not hold or free a test's swap)."""
    state = tmp_path / "release-state"
    state.mkdir()
    monkeypatch.setenv("SM_RELEASE_STATE", str(state))
    monkeypatch.setattr(rc, "PS", ("true",))
    return state


ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "ada@example.org", "GIT_COMMITTER_NAME": "Ada", "GIT_COMMITTER_EMAIL": "ada@example.org"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, text=True, env=ENV, timeout=30).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    for name in ("a", "b"):
        (r / name).write_text(name)
        git(r, "add", name)
        git(r, "commit", "-q", "-m", f"fix: {name}")
        if name == "a":
            git(r, "tag", "v0.0.2")
    return r


def fake_api(sha: str, *, head=None, state="success", description="APPROVE reviewer=rita", merged=True, context="Gate review",
             login="owner", runs=None, suites=None, tree=None, repo=None, fail=None, releases=None):
    """GitHub, faked. `tree` is the head's tree (default: the merged commit's own tree, i.e. exactly what was merged)."""
    def get(path: str):
        if fail and fail in path:
            raise rc.Refused("API down")
        if path.endswith("/pulls"):
            commit = path.split("/")[-2]
            return [{"number": 7, "base": {"ref": "main", "repo": {"full_name": rc.REPO}}, "merge_commit_sha": commit,
                     "merged_at": "2026-11-21T10:00:00Z" if merged else None, "head": {"sha": head or commit}}]
        if "/actions/runs" in path:
            return {"workflow_runs": [w for w in (suites or {}).get(path.rsplit("=", 1)[-1], [])]}
        if "/check-runs" in path:
            return {"check_runs": runs or []}
        if "/statuses" in path:
            return [{"context": context, "state": state, "description": description, "creator": {"login": login}}]
        if "/git/commits/" in path:
            return {"tree": {"sha": tree if tree is not None else git(repo, "rev-parse", f"{path.rsplit('/', 1)[-1]}^{{tree}}")}}
        if path.endswith("GATE_REVIEW_CREATORS"):
            return {"value": "owner, helper"}
        if path.endswith("releases/latest"):
            return {"tag_name": "v0.0.3"}
        if "/releases?" in path:
            return releases or []
        raise AssertionError(path)
    return get


@pytest.fixture(autouse=True)
def creators_env(monkeypatch):
    monkeypatch.setenv("SM_GATE_CREATORS", "owner,helper")
    sys.modules["release_ci"] = rc


def live(monkeypatch, getter):
    """The live GitHub that promote_verdict re-verifies against (release_ci.api)."""
    monkeypatch.setattr(rc, "api", lambda path, run=None: getter(path))
    return getter


def no_cz(*cmd, **kw):  # commitizen unavailable: the patch-bump fallback
    if cmd[0] == "uv":
        raise rc.Refused("no cz")
    return rc.sh(*cmd, **kw)


@pytest.mark.parametrize(("target", "repository"), [("other", rc.OFFICIAL_REPO), ("main", "example/steuermaschine")])
def test_official_release_rejects_a_merge_from_another_target(repo, target, repository):
    sha = git(repo, "rev-parse", "HEAD")
    get = fake_api(sha, repo=repo)

    def wrong_target(path):
        response = get(path)
        if path.endswith("/pulls"):
            response[0]["base"] = {"ref": target, "repo": {"full_name": repository}}
        return response

    with pytest.raises(rc.Refused, match="not merged from a pull request"):
        rc.gate(repo, sha, wrong_target, no_cz)


@pytest.mark.parametrize(("proposed", "expected"), [
    ("0.2.0", "0.2.0"), ("0.1.0", "0.1.1"), ("0.0.9", "0.1.1"), ("unknown", "0.1.1"),
])
def test_next_version_uses_release_tags_instead_of_the_package_version(repo, proposed, expected):
    git(repo, "tag", "v0.1.0", "HEAD~1")
    pyproject = repo / "pyproject.toml"
    source = ('[project]\nversion = "0.0.2"\n[tool.commitizen]\nversion_provider = "uv"\n'
              'major_version_zero = true\ntag_format = "v$version"\n')
    pyproject.write_text(source)

    def run(*cmd, **kw):
        if cmd[0] == "uv":
            config = Path(cmd[cmd.index("--config") + 1])
            assert json.loads(config.read_bytes()) == {"commitizen": {
                "version_provider": "scm", "major_version_zero": True, "tag_format": "v$version",
            }}
            assert cmd[-3:] == ("bump", "--get-next", "--yes")
            return proposed
        return rc.sh(*cmd, **kw)

    assert rc.next_version(repo, run) == expected
    assert rc.next_version(repo, run) == expected  # the same commit and tags resume at the same version
    assert pyproject.read_text() == source


def test_official_release_accepts_the_exact_merge_without_fetching_review(repo):
    sha = git(repo, "rev-parse", "HEAD")
    out = rc.gate(repo, sha, fake_api(sha, repo=repo, fail="check-runs"), no_cz)
    assert out == {"version": "0.0.3", "reviewer": "", "pr": "7", "head": sha}


@pytest.mark.parametrize("over, why", [
    ({"state": "failure"}, "no `Gate review` success"),
    ({"context": "other"}, "no `Gate review` success"),
    ({"description": "looks fine"}, "not `APPROVE reviewer=NAME`"),
    ({"merged": False}, "no review verdict"),
    ({"description": "APPROVE reviewer=Ada"}, "is an author"),
    ({"login": "stranger"}, "not in GATE_REVIEW_CREATORS"),
    ({"login": "github-actions[bot]"}, "not in GATE_REVIEW_CREATORS"),
    ({"tree": "t" * 40}, "is not what was reviewed"),
    ({"fail": "git/commits"}, "API down"),
    ({"fail": "statuses"}, "API down"),
])
def test_other_repositories_keep_the_independent_verdict_requirement(repo, over, why, monkeypatch):
    monkeypatch.setattr(rc, "REPO", "example/steuermaschine")
    sha = git(repo, "rev-parse", "HEAD")
    with pytest.raises(rc.Refused, match=why):
        rc.gate(repo, sha, fake_api(sha, repo=repo, **over), no_cz)


def test_official_release_refuses_a_different_tree_even_with_green_checks(repo):
    sha = git(repo, "rev-parse", "HEAD")
    with pytest.raises(rc.Refused, match="differs from the head"):
        rc.gate(repo, sha, fake_api(sha, repo=repo, tree="f" * 40), no_cz)


def test_a_commit_already_in_a_release_is_skipped(repo):
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "v0.0.3")
    with pytest.raises(rc.AlreadyReleased, match="already in a release"):
        rc.gate(repo, sha, fake_api(sha, repo=repo), no_cz)


def test_a_direct_push_has_no_pull_request(repo):
    sha = git(repo, "rev-parse", "HEAD")
    with pytest.raises(rc.Refused, match="not merged from a pull request"):
        rc.verdict_for(sha, lambda path: [])


def test_the_gate_writes_the_workflow_outputs(repo, tmp_path, monkeypatch, capsys):
    sha = git(repo, "rev-parse", "HEAD")
    out = tmp_path / "out"
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(rc, "gate", lambda r, s: {"version": "9.9.9", "reviewer": "rita", "pr": "7", "head": "x"})
    assert rc.main(["gate", "--sha", sha]) == 0
    assert "release=true" in out.read_text() and "version=9.9.9" in out.read_text()
    monkeypatch.setattr(rc, "gate", lambda r, s: (_ for _ in ()).throw(rc.AlreadyReleased("in v0.0.3")))
    assert rc.main(["gate", "--sha", sha]) == 0 and out.read_text().endswith("release=false\n")
    out.write_text("")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(rc, "gate", lambda r, s: (_ for _ in ()).throw(rc.Refused("no verdict")))
    assert rc.main(["gate", "--sha", sha]) == 1 and out.read_text() == "release=false\n"  # a refusal is red, never a quiet green
    assert "::error title=Not released::no verdict" in capsys.readouterr().out


def test_record_sets_the_status_on_the_pr_head():
    calls = []

    def run(*cmd, **kw):
        calls.append(cmd)
        return '{"head": {"sha": "%s"}}' % ("c" * 40) if "statuses" not in cmd[2] else ""

    assert rc.record(7, "rita", run) == "c" * 40
    assert calls[-1][2] == f"repos/{rc.REPO}/statuses/{'c' * 40}" and "description=APPROVE reviewer=rita" in calls[-1]


def test_loops_are_the_agents_that_run_the_stable_sm(tmp_path):
    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "a.queue.plist").write_text("<string>/Users/x/.local/bin/sm</string>")
    (agents / "b.follow.plist").write_text("<string>/Users/x/Code/steuermaschine-follow/bin/release_ci.py</string>")
    (agents / "c.other.plist").write_text("<string>/usr/bin/true</string>")
    assert rc.loops(tmp_path) == ["a.queue"]


WHEELS = {"steuermaschine": b"core-wheel", "steuermaschine-heinzel": b"plugin-wheel"}
T0 = 1_800_000_000.0  # the follower's clock in these tests


def wheel_name(name: str, version: str = "0.0.3") -> str:
    return f"{name.replace('-', '_')}-{version}-py3-none-any.whl"


def fake_pypi(blobs=None, version="0.0.3"):
    blobs = blobs or WHEELS

    def files(name: str, v: str):
        if v != version or name not in blobs:
            return None
        return [{"filename": wheel_name(name, v), "sha256": hashlib.sha256(blobs[name]).hexdigest(),
                 "url": f"https://files.pythonhosted.org/{wheel_name(name, v)}", "kind": "bdist_wheel"}]
    return files


def release_assets(blobs=None, version="0.0.3", draft=False, target=""):
    blobs = blobs or WHEELS
    assets = [{"name": wheel_name(n, version), "digest": "sha256:" + hashlib.sha256(b).hexdigest()} for n, b in blobs.items()]
    return [{"tag_name": f"v{version}", "draft": draft, "target_commitish": target, "assets": assets}]


@pytest.fixture
def follower(repo, tmp_path):
    """A stable install whose live release is the first commit (built from a commit, the old layout), a clone (the repo
    itself) holding the release's bin/promote_lib.sh and migrate_config.py, and a launchd loop that runs the stable sm."""
    live_commit = git(repo, "rev-parse", "HEAD~1")
    stable = tmp_path / "stable"
    (stable / "releases" / live_commit[:12]).mkdir(parents=True)
    (stable / "current").symlink_to(f"releases/{live_commit[:12]}")
    (repo / "bin").mkdir()
    # the real switch helpers, with no admission step running (the Mini's own steps must not hold up the test)
    (repo / "bin" / "promote_lib.sh").write_text(f". {BIN / 'promote_lib.sh'}\nbusy_steps() {{ :; }}\n")
    (repo / "bin" / "migrate_config.py").write_text("")
    (repo / ".python-version").write_text("3.15\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "chore: helpers")
    git(repo, "tag", "v0.0.3")
    cand = git(repo, "rev-parse", "HEAD")
    git(repo, "remote", "add", "origin", str(repo))
    home = tmp_path / "home"
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    (home / "Library" / "LaunchAgents" / "q.plist").write_text("<string>/Users/x/.local/bin/sm</string>")
    return stable, repo, home, cand


FAKE_SM = """#!/bin/sh
case "$*" in
  --help) echo "Commands, in the order of a working day" ;;
  "self config") echo "plugin: heinzel (loaded)" ;;
  "self plugins") echo "1. heinzel (base)" ;;
  *) exit ${SMOKE_RC:-1} ;;
esac
"""


MOVES_STATE = "state_to_move() { echo '/old/queue -> /new/queue'; }\n"  # only such a release waits for the commands that write


def fake_run(calls, smoke=FAKE_SM):
    """gh and launchctl are recorded; `uv venv` makes a venv whose sm and python are scripts; `uv pip install` and the
    config migration are recorded and write what they would; git runs."""
    def run(*cmd, **kw):
        if cmd[:2] == ("git", "fetch") and f"https://github.com/{rc.REPO}.git" in cmd:
            return rc.sh(*(arg if arg != f"https://github.com/{rc.REPO}.git" else "origin" for arg in cmd), **kw)
        if cmd[0] in ("gh", "launchctl"):
            calls.append(cmd)
            return ""
        if cmd[:2] == ("uv", "venv"):
            calls.append(cmd)
            vbin = Path(cmd[-1]) / "bin"
            vbin.mkdir(parents=True)
            (vbin / "steuermaschine").write_text(smoke)
            (vbin / "python").write_text("#!/bin/sh\nexit 0\n")
            for f in vbin.iterdir():
                f.chmod(0o755)
            return ""
        if cmd[:3] == ("uv", "pip", "install"):
            calls.append(cmd)
            site = Path(cmd[cmd.index("--python") + 1]).parent.parent / "lib" / "site-packages" / "steuermaschine"
            site.mkdir(parents=True)
            (site / "__init__.py").write_text("# installed package fixture\n")
            return ""
        if cmd[0].endswith("/venv/bin/python"):
            calls.append(cmd)
            Path(cmd[-1]).write_text("[project]\n")
            return ""
        return rc.sh(*cmd, **kw)
    return run


def fetcher(blobs=None):
    def fetch(url: str, path: Path) -> None:
        name = next(n for n in (blobs or WHEELS) if url.endswith(wheel_name(n)))
        path.write_bytes((blobs or WHEELS)[name])
    return fetch


def test_the_follower_installs_the_pypi_wheel_pair_switches_and_restarts_loops(follower, monkeypatch):
    stable, clone, home, cand = follower
    api_get = fake_api(cand, repo=clone, releases=release_assets())
    calls: list = []
    msg = rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0)
    assert msg.startswith("v0.0.3 (") and "is the canary" in msg and "builders stay on" in msg
    assert os.readlink(stable / "current") != "releases/v0.0.3" and os.readlink(stable / "canary") == "releases/v0.0.3"
    assert not (stable / "bin" / "sm").exists() and (stable / "bin" / "sm-canary").is_file()  # builders' launcher untouched
    assert not [c for c in calls if c[0] == "launchctl"]  # installed beside the live one; nothing restarted
    assert "is the canary for 100s more" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 200)
    msg = rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    assert "passed its canary tick and is live for all from the PyPI wheels; restarted 1 loop(s)" in msg
    assert not (stable / "canary").exists() and not (stable / "canary.json").exists()
    assert os.readlink(stable / "current") == "releases/v0.0.3" and (stable / "previous").is_symlink()
    assert os.readlink(home / ".local" / "bin" / "sm") == str(stable / "bin" / "sm")
    meta = json.loads((stable / "releases" / "v0.0.3" / "release.json").read_text())
    assert meta["commit"] == cand and meta["head"] == cand and "reviewer" not in meta and set(meta["wheels"]) == {wheel_name(n) for n in WHEELS}
    install = next(c for c in calls if c[:3] == ("uv", "pip", "install"))
    assert [Path(a).name for a in install[-2:]] == [wheel_name("steuermaschine"), wheel_name("steuermaschine-heinzel")]
    assert ("uv", "venv", "--quiet", "--managed-python", "--python", "3.15", str(stable / "releases" / "v0.0.3" / "venv")) in calls
    assert calls[-1][:2] == ("launchctl", "kickstart") and "-k" not in calls[-1] and calls[-1][2].endswith("/q")  # no tick killed
    assert (stable / "releases" / "v0.0.3" / "live-at").is_file()
    assert rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 400) == "v0.0.3 is live"
    import promote_verdict as pv
    assert pv.promoted_base(stable, clone) == cand  # the fallback bin/promote still finds the reviewed base of a wheel release


@pytest.mark.parametrize("over, why", [
    ({"pypi": fake_pypi({"steuermaschine": b"core-wheel"})}, "steuermaschine-heinzel 0.0.3 is not on PyPI"),
    ({"pypi": fake_pypi({**WHEELS, "steuermaschine": b"other"})}, "PyPI sha256 .* differs from the release asset"),
    ({"releases": release_assets({"steuermaschine": b"core-wheel"})}, "is on PyPI but not on the release"),
    ({"fetch": fetcher({**WHEELS, "steuermaschine-heinzel": b"tampered"})}, "downloaded from PyPI does not have the sha256"),
    ({"merged": False}, "not merged from a pull request"),
    ({"smoke": FAKE_SM.replace("plugin: heinzel (loaded)", "plugin: None")}, "smoke: sm self config"),
])
def test_the_follower_switches_nothing_unless_pypi_the_release_the_verdict_and_the_smoke_agree(follower, over, why):
    stable, clone, home, cand = follower
    api_get = fake_api(cand, repo=clone, releases=over.get("releases") or release_assets(),
                       **{k: v for k, v in over.items() if k == "merged"})
    calls: list = []
    with pytest.raises(rc.Refused, match=why):
        rc.follow(stable, clone, home, fake_run(calls, over.get("smoke", FAKE_SM)), api_get, over.get("pypi") or fake_pypi(),
                  over.get("fetch") or fetcher())
    assert os.readlink(stable / "current") != "releases/v0.0.3"
    assert not [c for c in calls if c[0] == "launchctl"]


def test_the_follower_never_goes_back(follower):
    stable, clone, home, cand = follower
    git(clone, "checkout", "-q", "-b", "side", "v0.0.2")
    (clone / "side").write_text("s")
    git(clone, "add", "side")
    git(clone, "commit", "-q", "-m", "fix: side")
    side = git(clone, "rev-parse", "HEAD")
    (stable / "current").unlink()
    (stable / "releases" / side[:12]).mkdir()
    (stable / "current").symlink_to(f"releases/{side[:12]}")
    api_get = fake_api(cand, repo=clone, releases=release_assets())
    with pytest.raises(rc.Refused, match="does not descend"):
        rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher())
    newer = stable / "releases" / "v0.0.4"
    newer.mkdir()
    (newer / "release.json").write_text(json.dumps({"version": "0.0.4", "commit": side}))
    (stable / "current").unlink()
    (stable / "current").symlink_to("releases/v0.0.4")
    with pytest.raises(rc.Refused, match=r"not newer than the live v0\.0\.4"):
        rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher())


def test_a_switch_held_by_a_running_step_waits_and_the_next_run_switches(follower, monkeypatch, capsys):
    stable, clone, home, cand = follower
    lib = clone / "bin" / "promote_lib.sh"
    busy = home / "busy"
    busy.touch()
    lib.write_text(lib.read_text() + MOVES_STATE + 'wait_idle() { [ ! -f "$HOME/busy" ]; }\n')  # a write step runs for longer than the wait
    git(clone, "commit", "-q", "-am", "chore: busy")
    git(clone, "tag", "-f", "v0.0.3")  # the follower runs the helpers of the release it installs
    cand = git(clone, "rev-parse", "HEAD")
    api_get = fake_api(cand, repo=clone, releases=release_assets())
    calls: list = []
    assert "is the canary" in rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0)
    with pytest.raises(rc.Wait, match="the next run swaps"):
        rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    assert not [c for c in calls if c[0] == "launchctl"] and (stable / "current").resolve().name != "v0.0.3"
    busy.unlink()
    calls.clear()
    assert "is live" in rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0 + 600)
    assert not [c for c in calls if c[:2] == ("uv", "venv")]  # the installed, smoked release is switched, not rebuilt


def test_the_ci_receipt_passes_the_promote_check_and_a_foreign_recorder_does_not(follower, monkeypatch):
    stable, clone, _home, cand = follower
    live(monkeypatch, fake_api(cand, repo=clone))
    import promote_verdict as pv
    pv.record_ci(stable, clone, cand, "rita", "ci v0.0.3 url", "now")
    assert pv.check(stable, clone, cand)["reviewer"] == "rita"
    path = stable / "verdicts" / cand
    path.write_text(path.read_text().replace("recorded-by: ci-follower", "recorded-by: someone"))
    with pytest.raises(pv.Refused, match="recorded by someone"):
        pv.check(stable, clone, cand)
    path.write_text(path.read_text().replace("recorded-by: someone", "recorded-by: ci-follower").replace("source: ci ", "source: by hand "))
    with pytest.raises(pv.Refused, match="recorded by ci-follower"):
        pv.check(stable, clone, cand)


def test_a_local_receipt_alone_is_never_trusted(follower, monkeypatch):
    import promote_verdict as pv
    stable, clone, _home, cand = follower
    live(monkeypatch, fake_api(cand, repo=clone))
    pv.record_ci(stable, clone, cand, "rita", "ci v0.0.3 url", "now")
    assert pv.check(stable, clone, cand)["reviewer"] == "rita"
    for over, why in [({"tree": "t" * 40}, "is not what was reviewed"), ({"state": "failure"}, "no `Gate review` success"),
                      ({"fail": "statuses"}, "API down"), ({"description": "APPROVE reviewer=other"}, "receipt names rita")]:
        live(monkeypatch, fake_api(cand, repo=clone, **over))
        with pytest.raises(pv.Refused, match=why):
            pv.check(stable, clone, cand)
    (stable / "verdicts" / cand).unlink()
    live(monkeypatch, fake_api(cand, repo=clone, fail="statuses"))
    with pytest.raises(pv.Refused, match="cannot be verified live"):
        pv.record_ci(stable, clone, cand, "rita", "ci v0.0.3 url", "now")
    assert not (stable / "verdicts" / cand).exists()


def test_a_hand_receipt_without_the_ci_marks_is_not_a_ci_receipt(follower, monkeypatch):
    import promote_verdict as pv
    stable, clone, _home, cand = follower
    live(monkeypatch, fake_api(cand, repo=clone, fail="pulls"))  # a normal `record` receipt never asks GitHub
    live_commit = git(clone, "rev-parse", (stable / "current").resolve().name)
    (stable / "verdicts").mkdir()
    (stable / "verdicts" / cand).write_text(f"commit: {cand}\nbase: {live_commit}\nreviewer: rita\nat: now\nVERDICT: APPROVE\n")
    assert pv.check(stable, clone, cand)["reviewer"] == "rita"


def test_the_workflow_check_run_is_a_verdict_only_from_the_gate_review_run(repo):
    sha = git(repo, "rev-parse", "HEAD")
    good = [{"id": 5, "name": "Gate review", "conclusion": "success", "app": {"slug": "github-actions"}, "check_suite": {"id": 77}}]
    run = {"path": ".github/workflows/gate-review.yml", "event": "pull_request_target", "head_sha": sha, "conclusion": "success"}
    assert rc.verdict_for(sha, fake_api(sha, repo=repo, runs=good, suites={"77": [run]}, state="failure"))[2] == "gate-review-workflow"
    bad = [
        (good, {"77": [{**run, "path": ".github/workflows/ci.yml"}]}),  # a forged job named `Gate review` in the PR's own ci.yml
        (good, {"77": [{**run, "event": "pull_request"}]}),
        (good, {"77": [{**run, "head_sha": "f" * 40}]}),
        (good, {"77": [{**run, "conclusion": "failure"}]}),
        (good, {}),  # no Actions run behind the check suite
        ([{**good[0], "check_suite": None}], {"77": [run]}),
        ([{**good[0], "app": {"slug": "evil-app"}}], {"77": [run]}),
        ([{**good[0], "conclusion": "failure"}], {"77": [run]}),
        ([good[0], {**good[0], "id": 9, "conclusion": "failure"}], {"77": [run]}),
    ]
    for runs, suites in bad:
        with pytest.raises(rc.Refused, match="no `Gate review` success"):
            rc.verdict_for(sha, fake_api(sha, repo=repo, runs=runs, suites=suites, state="failure"))
    with pytest.raises(rc.Refused, match=r"does not come from \.github/workflows/gate-review\.yml"):
        rc.verdict_for(sha, fake_api(sha, repo=repo, runs=good, suites={"77": [{**run, "path": ".github/workflows/ci.yml"}]}, state="failure"))


def test_the_allowlist_comes_from_the_repo_variable_and_fails_closed(repo, monkeypatch):
    sha = git(repo, "rev-parse", "HEAD")
    monkeypatch.delenv("SM_GATE_CREATORS")
    assert rc.verdict_for(sha, fake_api(sha, repo=repo))[2] == "rita"  # the variable fake names owner and helper
    monkeypatch.setenv("SM_GATE_CREATORS", "")
    with pytest.raises(rc.Refused, match="not in GATE_REVIEW_CREATORS"):
        rc.verdict_for(sha, fake_api(sha, repo=repo))


def test_only_the_released_merge_needs_its_verdict(repo):
    first = git(repo, "rev-parse", "HEAD")
    (repo / "c").write_text("c")
    git(repo, "add", "c")
    git(repo, "commit", "-q", "-m", "fix: c")
    tip = git(repo, "rev-parse", "HEAD")
    base = fake_api(tip, repo=repo)

    def get(path: str):  # the older merge has no verdict (it predates the Gate review check): it is released with the tip
        if f"commits/{first}/" in path:
            raise AssertionError("an earlier merge was asked for its verdict")
        return base(path)

    assert rc.gate(repo, tip, get, no_cz)["pr"] == "7"


def built(dist: Path, version: str = "0.0.3", names=("steuermaschine", "steuermaschine-heinzel")) -> Path:
    dist.mkdir(exist_ok=True)
    for n in names:
        (dist / wheel_name(n, version)).write_bytes(WHEELS[n])
    return dist


def test_the_draft_keeps_the_built_files_before_pypi(tmp_path):
    dist = built(tmp_path / "dist")
    calls: list = []
    out = rc.draft("0.0.3", "a" * 40, dist, fake_api("x"), fake_run(calls), lambda n, v: None)
    assert out == f"draft v0.0.3 of {'a' * 12} with 2 file(s)"
    cmd = calls[-1]
    assert cmd[:4] == ("gh", "release", "create", "v0.0.3") and "--draft" in cmd and cmd[cmd.index("--target") + 1] == "a" * 40
    assert hashlib.sha256(WHEELS["steuermaschine"]).hexdigest() in cmd[cmd.index("--notes") + 1]


@pytest.mark.parametrize("releases, pypi, names, why", [
    (release_assets(draft=True, target="b" * 40), None, None, "is a draft of bbbbbbbbbbbb, not of aaaaaaaaaaaa"),
    (release_assets(draft=False, target="a" * 40), None, None, "is published already"),
    ([], fake_pypi(), None, "steuermaschine 0.0.3 is on PyPI but there is no release v0.0.3"),
    ([], None, ("steuermaschine",), "dist has no wheel of steuermaschine-heinzel 0.0.3"),
])
def test_the_draft_refuses_rather_than_overwrite(tmp_path, releases, pypi, names, why):
    dist = built(tmp_path / "dist", names=names or ("steuermaschine", "steuermaschine-heinzel"))
    calls: list = []
    with pytest.raises(rc.Refused, match=why):
        rc.draft("0.0.3", "a" * 40, dist, fake_api("x", releases=releases), fake_run(calls), pypi or (lambda n, v: None))
    assert not calls


def test_a_rerun_of_the_same_merge_resumes_with_the_draft_files(tmp_path):
    dist = built(tmp_path / "dist")
    (dist / "stale.whl").write_text("rebuilt, not the same bytes")
    calls: list = []
    out = rc.draft("0.0.3", "a" * 40, dist, fake_api("x", releases=release_assets(draft=True, target="a" * 40)), fake_run(calls), fake_pypi())
    assert out.startswith("resume v0.0.3")
    assert calls == [("gh", "release", "download", "v0.0.3", "--repo", rc.REPO, "--dir", str(dist), "--clobber")]
    assert not list(dist.glob("*"))  # the rebuilt files are gone; the draft's own are downloaded


def test_the_acceptance_match_compares_pypi_with_the_release():
    get = fake_api("x", releases=release_assets())
    assert [w["filename"] for w in rc.matching_wheels("0.0.3", get, fake_run([]), fake_pypi())] == [wheel_name(n) for n in WHEELS]
    with pytest.raises(rc.Refused, match="differs from the release asset"):
        rc.matching_wheels("0.0.3", get, fake_run([]), fake_pypi({**WHEELS, "steuermaschine-heinzel": b"x"}))


def test_pypi_answers(monkeypatch):
    import io
    import urllib.error

    def opener(code):
        def fn(url, timeout):
            if code == 200:
                return io.BytesIO(json.dumps({"urls": [{"filename": "f.whl", "digests": {"sha256": "ab"}, "url": "u", "packagetype": "bdist_wheel"}]}).encode())
            raise urllib.error.HTTPError(url, code, "x", {}, None)  # type: ignore[arg-type]
        return fn

    monkeypatch.setattr(rc.urllib.request, "urlopen", opener(200))
    assert rc.pypi_has("1.0.0") is True
    assert rc.pypi_files("steuermaschine-heinzel", "1.0.0") == [{"filename": "f.whl", "sha256": "ab", "url": "u", "kind": "bdist_wheel"}]
    monkeypatch.setattr(rc.urllib.request, "urlopen", opener(404))
    assert rc.pypi_has("1.0.0") is False
    monkeypatch.setattr(rc.urllib.request, "urlopen", opener(503))
    with pytest.raises(rc.Refused, match="503"):
        rc.pypi_has("1.0.0")
    monkeypatch.setattr(rc.urllib.request, "urlopen", lambda url, timeout: (_ for _ in ()).throw(urllib.error.URLError("down")))
    with pytest.raises(rc.Refused, match="cannot be read"):
        rc.pypi_has("1.0.0")


def test_the_follower_downloads_only_pypi_files(tmp_path):
    with pytest.raises(rc.Refused, match="not a PyPI file URL"):
        rc.download("https://example.org/x.whl", tmp_path / "x.whl")


UVX = 'uvx --python 3.15 --from "steuermaschine==$VERSION" --with "steuermaschine-heinzel==$VERSION"'


def test_the_workflow_releases_both_packages_in_lockstep_and_marks_latest_only_after_acceptance():
    flow = (BIN.parent / ".github" / "workflows" / "release.yml").read_text()
    order = [flow.index(s) for s in ("release_ci.py gate", "release_ci.py draft", "packages-dir: out/core/", "packages-dir: out/plugin/",
                                     "--draft=false --latest=false", "release_ci.py match", UVX, "--latest\n")]
    assert order == sorted(order)
    assert flow.count("skip-existing: true") == 6 and "workflow_dispatch" not in flow  # each package: the upload and two bounded retries
    assert flow.count("gh-action-pypi-publish@") == 6 and "attestations:" not in flow  # attestations stay at the action's default, on
    assert "uv version --package steuermaschine-heinzel" in flow and "Requires-Dist: steuermaschine==${VERSION}" in flow
    assert "timings.json" in flow
    assert flow.index("cd \"$(mktemp -d)\"") < flow.index("> steuermaschine.toml") < flow.index("sm_from_pypi --refresh sm -h")
    assert "--no-build-package steuermaschine --no-build-package steuermaschine-heinzel" in flow
    assert 'grep -Fxq "project: release-smoke   plugin: heinzel (loaded)" config.txt' in flow
    assert 'grep -q "^R sm alarm list" tree.txt' in flow


# ----------------------------------------------------------------------------- the gate: a squash of a branch behind main
def behind_branch_squash(repo: Path, extra: bool = False) -> tuple[str, str]:
    """PR head c branched from v0.0.2 (main moved on to b since); the squash on main is b plus c (plus d when EXTRA)."""
    git(repo, "checkout", "-q", "-b", "pr", "v0.0.2")
    (repo / "c").write_text("c")
    git(repo, "add", "c")
    git(repo, "commit", "-q", "-m", "fix: c")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    (repo / "c").write_text("c")
    if extra:
        (repo / "d").write_text("not reviewed")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "fix: c (#7)")
    return git(repo, "rev-parse", "HEAD"), head


@pytest.mark.parametrize("extra", [False, True])
def test_a_squash_of_a_branch_behind_main_is_refused_whatever_it_adds(repo, extra):
    """Only the exact tree of the reviewed head is a release: the ruleset requires up-to-date branches, so the merged tree is that head."""
    sha, head = behind_branch_squash(repo, extra=extra)
    assert git(repo, "rev-parse", f"{sha}^{{tree}}") != git(repo, "rev-parse", f"{head}^{{tree}}")
    with pytest.raises(rc.Refused, match=r"is not what was reviewed: its tree .* differs from the head"):
        rc.verify(repo, sha, fake_api(sha, head=head, repo=repo), rc.sh)


# ----------------------------------------------------------------------------- canary, Core window, rollback
def to_canary(follower, calls, smoke=FAKE_SM):
    stable, clone, home, cand = follower
    api_get = fake_api(cand, repo=clone, releases=release_assets())
    assert "is the canary" in rc.follow(stable, clone, home, fake_run(calls, smoke), api_get, fake_pypi(), fetcher(), now=T0)
    return api_get


def test_a_verified_existing_install_can_be_reused_without_fetching_or_installing_wheels(follower):
    stable, clone, home, _ = follower
    get = to_canary(follower, [])
    (stable / "canary").unlink()
    calls: list = []
    result = rc.follow(stable, clone, home, fake_run(calls), get, fake_pypi(), now=T0 + 1)
    assert "is the canary" in result and not calls
    assert os.readlink(stable / "canary") == "releases/v0.0.3"


@pytest.mark.parametrize("field", ["version", "commit", "pr", "reviewer", "wheels", "retained-wheel", "missing-manifest",
                                   "installed-module", "installed-launcher"])
def test_a_corrupt_existing_install_is_never_reused(follower, monkeypatch, field):
    stable, clone, home, _ = follower
    get = to_canary(follower, [])
    (stable / "canary").unlink()
    rel = stable / "releases" / "v0.0.3"
    manifest = rel / "release.json"
    if field == "retained-wheel":
        (rel / "wheels" / wheel_name("steuermaschine")).write_bytes(b"replaced wheel")
    elif field == "missing-manifest":
        manifest.unlink()
    elif field == "installed-module":
        (rel / "venv" / "lib" / "site-packages" / "steuermaschine" / "__init__.py").write_text("# replacement\n")
    elif field == "installed-launcher":
        (rel / "venv" / "bin" / "steuermaschine").write_text("#!/bin/sh\nexit 0\n")
    else:
        meta = json.loads(manifest.read_text())
        meta[field] = "mismatch"
        manifest.write_text(json.dumps(meta))
    monkeypatch.setattr(rc, "smoke", lambda *_: pytest.fail("ran unverified install"))
    calls: list = []
    with pytest.raises(rc.Refused, match=r"manifest|retained wheel|incomplete|installation seal"):
        rc.follow(stable, clone, home, fake_run(calls), get, fake_pypi(), now=T0 + 1)
    assert not (stable / "canary").is_symlink() and not calls and rel.is_dir()


@pytest.mark.parametrize("stage", ["download", "venv"])
def test_a_follower_owned_partial_install_can_retry_in_the_final_path(follower, stage):
    stable, clone, home, commit = follower
    get = fake_api(commit, repo=clone, releases=release_assets())
    calls: list = []
    run = fake_run(calls)
    fetch = fetcher()

    def interrupted_fetch(url, path):
        fetch(url, path)
        if stage == "download":
            raise rc.Refused("interrupted download")

    def interrupted_run(*cmd, **kwargs):
        result = run(*cmd, **kwargs)
        if stage == "venv" and cmd[:2] == ("uv", "venv"):
            raise rc.Refused("interrupted venv creation")
        return result

    with pytest.raises(rc.Refused, match="interrupted"):
        rc.follow(stable, clone, home, interrupted_run, get, fake_pypi(), interrupted_fetch, now=T0)
    rel = stable / "releases" / "v0.0.3"
    assert (rel / "install-in-progress.json").is_file() and not (rel / "release.json").exists()
    assert not (stable / "canary").is_symlink()
    assert "is the canary" in rc.follow(stable, clone, home, run, get, fake_pypi(), fetch, now=T0 + 1)
    assert (rel / "install.json").is_file() and not (rel / "install-in-progress.json").exists()
    [preserved] = list(rel.parent.glob(".preserved-v0.0.3-*/v0.0.3"))
    assert (preserved / "install-in-progress.json").is_file()
    assert all(str(rel / "venv") in cmd for cmd in calls if cmd[:2] == ("uv", "venv"))


def test_legacy_cached_install_is_preserved_and_rebuilt_without_executing_it(follower):
    stable, clone, home, _ = follower
    get = to_canary(follower, [])
    (stable / "canary").unlink()
    old = stable / "releases" / "v0.0.3"
    (old / "install.json").unlink()
    original = old / "venv" / "bin" / "steuermaschine"
    original.write_text("#!/bin/sh\nexit 99\n")
    assert "is the canary" in rc.follow(stable, clone, home, fake_run([]), get, fake_pypi(), fetcher(), now=T0 + 1)
    [preserved] = list(old.parent.glob(".preserved-v0.0.3-*/v0.0.3"))
    assert (preserved / "venv" / "bin" / "steuermaschine").read_text().endswith("exit 99\n")
    assert (old / "venv" / "bin" / "steuermaschine").read_text() == FAKE_SM


@pytest.mark.parametrize("case", ["sibling", "directory-symlink", "manifest-symlink", "tag-moved", "asset-changed", "stored-tag",
                                  "symlinked-launcher", "foreign-python", "repinned-install"])
def test_canary_refuses_replaced_target_or_evidence_before_smoke_and_swap(follower, monkeypatch, case):
    stable, clone, home, commit = follower
    get = to_canary(follower, [])
    rel = stable / "releases" / "v0.0.3"
    if case == "sibling":
        rel.rename(rel.with_name("v0.0.4"))
        (stable / "canary").unlink()
        (stable / "canary").symlink_to("releases/v0.0.4")
    elif case == "directory-symlink":
        rel.rename(rel.with_name("v0.0.4"))
        rel.symlink_to(rel.with_name("v0.0.4"))
    elif case == "manifest-symlink":
        (rel / "release.json").rename(rel / "other.json")
        (rel / "release.json").symlink_to(rel / "other.json")
    elif case == "tag-moved":
        git(clone, "commit", "-q", "--allow-empty", "-m", "chore: replacement")
        git(clone, "tag", "-f", "v0.0.3")
        get = fake_api(git(clone, "rev-parse", "HEAD"), repo=clone, releases=release_assets())
    elif case == "asset-changed":
        get = fake_api(commit, repo=clone, releases=release_assets({**WHEELS, "steuermaschine-heinzel": b"changed"}))
    elif case == "stored-tag":
        (stable / "canary.json").write_text(json.dumps({"tag": "../v0.0.3", "since": T0}))
    elif case == "foreign-python":
        interpreter = rel / "venv" / "bin" / "python"
        managed = home / "managed-python"
        managed.mkdir()
        monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(managed))
        interpreter.unlink()
        interpreter.symlink_to("/bin/sh")
    elif case == "repinned-install":
        git(clone, "commit", "-q", "--allow-empty", "-m", "chore: replacement")
        git(clone, "tag", "-f", "v0.0.3")
        new_commit = git(clone, "rev-parse", "HEAD")
        get = fake_api(new_commit, repo=clone, releases=release_assets())
        manifest = rel / "release.json"
        manifest.write_text(json.dumps(json.loads(manifest.read_text()) | {"commit": new_commit}))
    else:
        launcher = rel / "venv" / "bin" / "steuermaschine"
        launcher.rename(launcher.with_name("replacement"))
        launcher.symlink_to(launcher.with_name("replacement"))
    monkeypatch.setattr(rc, "smoke", lambda *_: pytest.fail("ran unverified canary"))
    calls: list = []
    before = os.readlink(stable / "current")
    with pytest.raises(rc.Refused, match=r"directory|manifest|sha256|canary\.json|local executable|since staging"):
        rc.follow(stable, clone, home, fake_run(calls), get, fake_pypi(), now=T0 + 300)
    assert os.readlink(stable / "current") == before and not calls


def test_a_legacy_canary_restages_with_bound_evidence_and_a_new_tick(follower, monkeypatch):
    stable, clone, home, _ = follower
    get = to_canary(follower, [])
    state = stable / "canary.json"
    legacy = json.loads(state.read_text())
    del legacy["release"]
    state.write_text(json.dumps(legacy))
    monkeypatch.setattr(rc, "smoke", lambda *_: pytest.fail("ran a legacy canary before restaging"))
    assert "its tick will restart" in rc.follow(stable, clone, home, fake_run([]), get, fake_pypi(), now=T0 + 400)
    assert not (stable / "canary").is_symlink() and not state.exists()
    assert "is the canary" in rc.follow(stable, clone, home, fake_run([]), get, fake_pypi(), now=T0 + 401)
    staged = json.loads(state.read_text())
    assert staged["since"] == T0 + 401 and staged["release"] == json.loads((stable / "canary" / "release.json").read_text())


def test_an_exit_70_of_the_canary_rejects_it_and_builders_never_leave_the_live_release(follower):
    stable, clone, home, _cand = follower
    calls: list = []
    api_get = to_canary(follower, calls)
    before = os.readlink(stable / "current")
    (stable / "exits.log").write_text(f"{int(T0) + 10} v0.0.3 70\n{int(T0) + 20} {before.split('/')[-1]} 70\n")
    with pytest.raises(rc.Alarm, match="REJECTED by its canary tick: 1 exit 70 of the canary"):
        rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    assert os.readlink(stable / "current") == before and not (stable / "canary").exists()
    assert not (stable / "bin" / "sm").exists()  # the rejected release never wrote the builders' launcher
    assert ("gh", "release", "edit", "v0.0.3", "--repo", rc.REPO, "--prerelease", "--latest=false") in calls
    assert "was rejected here" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 600)
    assert rc.main.__module__ and not [c for c in calls if c[0] == "launchctl"]


def test_a_replaced_canary_launcher_is_refused_before_its_probe(follower, monkeypatch):
    stable, clone, home, _cand = follower
    calls: list = []
    api_get = to_canary(follower, calls)
    bad = stable / "releases" / "v0.0.3" / "venv" / "bin" / "steuermaschine"
    bad.write_text(FAKE_SM.replace("plugin: heinzel (loaded)", "plugin: None"))
    monkeypatch.setattr(rc, "smoke", lambda *_: pytest.fail("executed replaced launcher"))
    with pytest.raises(rc.Refused, match="installation seal"):
        rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    assert not [cmd for cmd in calls if cmd[:3] == ("gh", "release", "edit")]


def test_a_red_probe_of_an_intact_canary_rejects_it(follower, monkeypatch):
    stable, clone, home, _ = follower
    calls: list = []
    get = to_canary(follower, calls)

    def red_probe(*_):
        raise rc.Refused("smoke: sm self config failed")

    monkeypatch.setattr(rc, "smoke", red_probe)
    with pytest.raises(rc.Alarm, match="REJECTED by its canary tick"):
        rc.follow(stable, clone, home, fake_run(calls), get, fake_pypi(), now=T0 + 300)
    assert not (stable / "canary").is_symlink()
    assert any(cmd[:3] == ("gh", "release", "edit") for cmd in calls)


def test_the_switch_rechecks_installed_bytes_after_waiting_for_idle(follower):
    stable, clone, home, _ = follower
    library = clone / "bin" / "promote_lib.sh"
    with library.open("a") as stream:
        stream.write(MOVES_STATE + 'wait_idle() { printf replacement >> "$REL/venv/bin/steuermaschine"; }\n')
    git(clone, "commit", "-q", "-am", "chore: switch wait fixture")
    git(clone, "tag", "-f", "v0.0.3")
    get = fake_api(git(clone, "rev-parse", "HEAD"), repo=clone, releases=release_assets())
    run = fake_run([])
    assert "is the canary" in rc.follow(stable, clone, home, run, get, fake_pypi(), fetcher(), now=T0)
    current = os.readlink(stable / "current")
    with pytest.raises(rc.Refused, match=r"swap to v0\.0\.3 failed"):
        rc.follow(stable, clone, home, run, get, fake_pypi(), now=T0 + 300)
    assert os.readlink(stable / "current") == current


def open_core_window(home: Path, version: str = "0.9.89") -> None:
    window = home / ".cache" / "sm-core-release-window"
    window.parent.mkdir(parents=True, exist_ok=True)
    window.write_text(json.dumps({"version": version, "opened": rc.now_stamp(T0)}))


@contextlib.contextmanager
def held_lock(path: Path) -> Iterator[None]:
    """Another process holds an exclusive flock on PATH, as the release runner does during a step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys\nf = open(sys.argv[1], 'a')\nfcntl.flock(f, fcntl.LOCK_EX)\n"
                               "print('held', flush=True)\nsys.stdin.read()", str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        yield
    finally:
        holder.communicate("")


def test_the_swap_proceeds_while_a_core_release_is_between_its_cut_and_live_ok(follower, monkeypatch, tmp_path):
    """Owner rule 12-12: sm is internal and current on every Mac; a Core release in flight is no reason to wait."""
    stable, clone, home, _cand = follower
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("SM_RELEASE_STATE", str(tmp_path / "state"))
    api_get = to_canary(follower, [])
    open_core_window(home)
    assert "is live for all" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    assert os.readlink(stable / "current") == "releases/v0.0.3" and not (stable / "canary").exists()


@pytest.mark.parametrize("name", ["release.lock", "release/v0.9.89.lock"])
def test_the_swap_waits_while_a_release_driver_step_holds_its_lock(follower, monkeypatch, tmp_path, name):
    stable, clone, home, _cand = follower
    state = tmp_path / "state"
    monkeypatch.setenv("SM_RELEASE_STATE", str(state))
    api_get = to_canary(follower, [])
    before = os.readlink(stable / "current")
    with held_lock(state / name):
        held = rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
        assert f"the swap waits: a release driver step holds {state / name}" in held
        assert os.readlink(stable / "current") == before and os.readlink(stable / "canary") == "releases/v0.0.3"
    assert (state / name).exists() and rc.flock_held(state / name) is False  # the probe never took or removed the lock
    assert "is live for all" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 600)


def test_a_lock_probe_never_takes_the_lock(tmp_path):
    lock = tmp_path / "release.lock"
    assert rc.flock_held(lock) is False and not lock.exists()  # no lock file: nothing holds it, and none is made
    lock.write_text("")
    with lock.open("a") as mine:
        assert rc.flock_held(lock) is False
        with held_lock(lock):
            assert rc.flock_held(lock) is True
            with pytest.raises(BlockingIOError):
                fcntl.flock(mine, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(mine, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free again: the probe left nothing behind


def unreadable(path: Path) -> bool:
    """chmod 000 hides PATH from this user (not from root)."""
    path.chmod(0)
    return not os.access(path, os.R_OK)


@pytest.mark.parametrize("what", ["lock", "directory"])
def test_the_swap_waits_on_a_lock_it_cannot_read(follower, monkeypatch, tmp_path, what):
    """Fails closed: a lock the probe cannot open, or a tail-lock directory it cannot list, holds the swap."""
    stable, clone, home, _cand = follower
    state = tmp_path / "state"
    (state / "release").mkdir(parents=True)
    target = state / "release.lock" if what == "lock" else state / "release"
    if what == "lock":
        target.write_text("")
    monkeypatch.setenv("SM_RELEASE_STATE", str(state))
    api_get = to_canary(follower, [])
    before = os.readlink(stable / "current")
    try:
        assert unreadable(target), "run as a user without root: chmod 000 must hide the lock"
        with pytest.raises(rc.Alarm) as alarm:  # never a normal state: loud on the first tick
            rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    finally:
        target.chmod(0o700)
    held = str(alarm.value)
    assert f"the swap waits: the release runner's lock {'directory ' if what == 'directory' else ''}{target}" in held
    assert "cannot be read" in held and os.readlink(stable / "current") == before
    assert os.readlink(stable / "canary") == "releases/v0.0.3"


def test_a_lock_probe_that_fails_counts_as_unreadable(tmp_path, monkeypatch):
    lock = tmp_path / "release.lock"
    lock.write_text("")

    def broken(*_args: object) -> bool:
        raise OSError("probe failed")

    monkeypatch.setattr(rc, "darwin_held", broken)
    monkeypatch.setattr(rc, "proc_held", broken)
    assert rc.flock_held(lock) == rc.UNREADABLE
    monkeypatch.setenv("SM_RELEASE_STATE", str(tmp_path))
    assert rc.release_step(tmp_path / "stable") == (f"the release runner's lock {lock} cannot be read", True)


def test_the_proc_locks_table_names_a_held_flock(tmp_path, monkeypatch):
    table = tmp_path / "locks"
    table.write_text("1: POSIX  ADVISORY  WRITE 10 08:01:77 0 EOF\n2: FLOCK  ADVISORY  WRITE 11 08:01:42 0 EOF\nbroken\n")
    monkeypatch.setattr(rc, "PROC_LOCKS", table)
    assert rc.proc_held(42) is True
    assert rc.proc_held(77) is False  # a POSIX lock is not the runner's flock
    monkeypatch.setattr(rc, "PROC_LOCKS", tmp_path / "absent")
    with pytest.raises(OSError):
        rc.proc_held(42)


def test_the_darwin_probe_reads_the_lock_type(tmp_path, monkeypatch):
    """Only the unpacking of struct flock, on any platform; the kernel's answer is proven by
    test_a_lock_probe_never_takes_the_lock and test_a_shared_lock_counts_as_held (real holders): keep both."""
    lock = tmp_path / "release.lock"
    lock.write_text("")
    for kind, held in ((rc.fcntl.F_WRLCK, True), (rc.fcntl.F_UNLCK, False)):
        monkeypatch.setattr(rc.sys, "platform", "darwin")
        monkeypatch.setattr(rc.fcntl, "fcntl", lambda _fd, _cmd, arg, kind=kind: arg[:-4] + rc.struct.pack("hh", kind, 0))
        assert rc.flock_held(lock) is held


def live_sm(stable: Path, script: str) -> None:
    exe = stable / "current" / "venv" / "bin" / "steuermaschine"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text("#!/bin/sh\n" + script)
    exe.chmod(0o755)


def test_the_release_state_is_the_one_the_live_release_names(tmp_path, monkeypatch):
    """Finding 3 of the PR 196 review: never a path derived by hand from the follower's own environment."""
    monkeypatch.delenv("SM_RELEASE_STATE")
    stable = tmp_path / "stable"
    (stable / "releases" / "v1").mkdir(parents=True)
    (stable / "current").symlink_to("releases/v1")
    (stable / "releases" / "v1" / "user-config.toml").write_text("")
    live_sm(stable, f'[ "$*" = "--format json self config" ] && [ -n "$STEUERMASCHINE_USER_CONFIG" ] && echo \'{{"home": "{tmp_path}/named"}}\'\n')
    assert rc.release_state(stable) == tmp_path / "named"
    live_sm(stable, "echo '{}'\n")
    assert "the live release does not name its state directory" in str(rc.release_state(stable))
    live_sm(stable, "echo 'not json'; exit 70\n")
    assert "does not name its state directory" in str(rc.release_state(stable))
    monkeypatch.setenv("SM_RELEASE_STATE", str(tmp_path / "own"))
    assert rc.release_state(stable) == tmp_path / "own"
    monkeypatch.delenv("SM_RELEASE_STATE")
    assert rc.release_state(tmp_path / "fresh") == Path.home() / ".local" / "state" / "steuermaschine" / "heinzel"  # no wheel release ran


def test_a_state_directory_that_does_not_exist_holds_the_swap(follower, monkeypatch, tmp_path):
    stable, clone, home, _cand = follower
    monkeypatch.setenv("SM_RELEASE_STATE", str(tmp_path / "elsewhere"))
    api_get = to_canary(follower, [])
    before = os.readlink(stable / "current")
    with pytest.raises(rc.Alarm, match=r"state directory .*elsewhere does not exist"):
        rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    assert os.readlink(stable / "current") == before and os.readlink(stable / "canary") == "releases/v0.0.3"


def test_a_shared_lock_counts_as_held(tmp_path):
    lock = tmp_path / "release.lock"
    lock.write_text("")
    holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys\nf = open(sys.argv[1])\nfcntl.flock(f, fcntl.LOCK_SH)\n"
                               "print('held', flush=True)\nsys.stdin.read()", str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        assert rc.flock_held(lock) is True
    finally:
        holder.communicate("")
    assert rc.flock_held(lock) is False


@pytest.mark.parametrize("line", [
    "4242 /Users/x/steuermaschine-stable/releases/v0.40.1/venv/bin/python /Users/x/steuermaschine-stable/releases/v0.40.1/venv/bin/steuermaschine release drive 0.9.92 --live",
    "4242 /bin/sh /Users/x/.local/bin/sm release 0.9.92 --live",
    "4242 steuermaschine --format json release resume 0.9.92 --live",
    "4242 /Users/x/.local/bin/sm mini update --minimum 0.9.92",
    "4242 steuermaschine daemon train --run 0.9.92",
    "4242 steuermaschine release ios 0.9.92",
])
def test_the_swap_waits_while_a_release_driver_runs_without_a_lock(follower, monkeypatch, line):
    """Finding 1: after the runner frees both locks the same driver still updates the Mini and waits for TestFlight."""
    stable, clone, home, _cand = follower
    api_get = to_canary(follower, [])
    before = os.readlink(stable / "current")
    monkeypatch.setattr(rc, "PS", ("printf", "1 /usr/bin/sm release\n2 sm release plugin chat\n3 grep sm\n" + line + "\n"))
    held = rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    assert held == f"v0.0.3 passed its canary tick; the swap waits: a release driver or its Mini/iOS tail runs: {line}"
    assert os.readlink(stable / "current") == before and not (home / ".cache" / "sm-promote-switch-pending").exists()  # quiet
    monkeypatch.setattr(rc, "PS", ("true",))
    assert "is live for all" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 600)
    assert not (stable / rc.HELD).exists()


def test_the_driver_check_reads_the_real_process_list(monkeypatch):
    monkeypatch.setattr(rc, "PS", ("ps", "-axo", "pid=,command="))
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()", "steuermaschine", "release", "drive", "9.9.9"], stdin=subprocess.PIPE)
    try:
        assert any("steuermaschine release drive 9.9.9" in line for line in rc.driver_processes() or [])
    finally:
        child.communicate(b"")


def test_the_driver_check_lists_every_driver_not_only_the_first_three(monkeypatch):
    lines = "\n".join(f"{n} steuermaschine release drive 9.9.{n}" for n in range(1, 6))
    monkeypatch.setattr(rc, "PS", ("printf", "%s\n", lines))
    assert len(rc.driver_processes() or []) == 5


def test_processes_that_cannot_be_listed_hold_the_swap(follower, monkeypatch):
    stable, clone, home, _cand = follower
    api_get = to_canary(follower, [])
    before = os.readlink(stable / "current")
    monkeypatch.setattr(rc, "PS", ("false",))
    with pytest.raises(rc.Alarm, match="the running processes cannot be listed"):
        rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    monkeypatch.setattr(rc, "PS", (str(Path("/nonexistent/ps")),))
    with pytest.raises(rc.Alarm, match="the running processes cannot be listed"):
        rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    assert os.readlink(stable / "current") == before


def test_a_hold_that_lasts_raises_an_alarm_and_still_does_not_swap(follower, quiet_release_host):
    """Finding 2: the successor of the stale-window limit; a hung driver holding vX.lock is loud after six hours."""
    stable, clone, home, _cand = follower
    api_get = to_canary(follower, [])
    before = os.readlink(stable / "current")
    with held_lock(quiet_release_host / "release" / "v0.9.92.lock"):
        assert "the swap waits: a release driver step holds" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
        assert "the swap waits" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300 + rc.HOLD_ALARM_SECONDS - 1)
        with pytest.raises(rc.Alarm, match=r"held for 6h since .*: no swap"):
            rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300 + rc.HOLD_ALARM_SECONDS)
    assert os.readlink(stable / "current") == before
    assert "is live for all" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300 + rc.HOLD_ALARM_SECONDS + 1)
    assert not (stable / rc.HELD).exists()


MIGRATING_SM = FAKE_SM.replace("""  *) exit""", """  "self migrate-state --help") exit 0 ;;
  "--format json self migrate-state --list") echo '{"moves": [{"old": "/old/queue", "new": "/new/queue", "state": "old"}]}' ;;
  "self migrate-state")
    "$VERIFIER_PYTHON" -c 'import fcntl, sys
f = open(sys.argv[1], "a")
try:
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("sm self migrate-state: a write command still runs after 0s (it holds " + sys.argv[1] + ")")' "$WRITERS" ;;
  *) exit""")


def test_a_write_command_under_a_switch_that_moves_state_is_a_wait_not_a_failure(follower, monkeypatch, tmp_path, capfd):
    """Finding 1: a process holds the writers' lock shared and no runner lock is held; migrate-state (the last gate in
    the switch) refuses, and the follower waits (exit 75) instead of failing; nothing swaps; the pending file is gone."""
    stable, clone, home, _cand = follower
    writers = tmp_path / "writers.lock"
    writers.write_text("")
    monkeypatch.setenv("WRITERS", str(writers))
    api_get = to_canary(follower, [], smoke=MIGRATING_SM)
    before = os.readlink(stable / "current")
    holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys\nf = open(sys.argv[1])\nfcntl.flock(f, fcntl.LOCK_SH)\n"
                               "print('held', flush=True)\nsys.stdin.read()", str(writers)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        with pytest.raises(rc.Wait, match=r"the swap waits: a write step still runs .*, for this release moves state"):
            rc.follow(stable, clone, home, fake_run([], MIGRATING_SM), api_get, fake_pypi(), fetcher(), now=T0 + 300)
        assert "v0.0.3 moves state, so the switch waits for the commands that write: /old/queue -> /new/queue" in capfd.readouterr().err
    finally:
        holder.communicate("")
    assert os.readlink(stable / "current") == before and not (home / ".cache" / "sm-promote-switch-pending").exists()
    assert json.loads((stable / rc.HELD).read_text())["tag"] == "v0.0.3"
    assert "is live for all" in rc.follow(stable, clone, home, fake_run([], MIGRATING_SM), api_get, fake_pypi(), fetcher(), now=T0 + 600)


def test_a_held_writers_lock_does_not_delay_a_switch_that_moves_nothing(follower, quiet_release_host, capfd):
    """24 Dec 2026: v0.74.0 passed its canary at 17:35, and `sm check`, `sm ship` and `release rc-follow` held it back in turn."""
    stable, clone, home, _cand = follower
    old = (stable / "current").resolve()
    (old / "words.py").write_text("SAID = 'from the release it began with'\n")
    writers = quiet_release_host / "writers.lock"
    api_get = to_canary(follower, [])
    running = subprocess.Popen([sys.executable, "-c", "import fcntl, sys\nf = open(sys.argv[1], 'a')\nfcntl.flock(f, fcntl.LOCK_SH)\nprint('held', flush=True)\n"
                                "sys.stdin.read()\nsys.path.insert(0, sys.argv[2])\nimport words\nprint(words.SAID)", str(writers), str(old)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert running.stdout is not None and running.stdout.readline().strip() == "held"
        assert "is live for all" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
        assert os.readlink(stable / "current") == "releases/v0.0.3" and running.poll() is None and rc.flock_held(writers)
    finally:
        said = running.communicate("")[0]
    assert said == "from the release it began with\n" and running.returncode == 0 and old.is_dir()  # it reads its own files after the switch too
    assert "write command" not in capfd.readouterr().err and not (stable / rc.HELD).exists()


def test_a_swap_that_moves_state_looks_for_a_quiet_moment_of_the_writers_before_it_announces_itself(follower, monkeypatch, quiet_release_host, capfd):
    """22 Dec 2026: the switch announced itself first and then waited 600 s for a suite, and every write command was refused meanwhile."""
    stable, clone, home, _cand = follower
    lib = clone / "bin" / "promote_lib.sh"
    lib.write_text(lib.read_text() + MOVES_STATE)
    git(clone, "commit", "-q", "-am", "chore: a release that moves state")
    git(clone, "tag", "-f", "v0.0.3")
    api_get = to_canary((stable, clone, home, git(clone, "rev-parse", "HEAD")), [])
    monkeypatch.setenv("SM_SWITCH_WAIT", "0")
    writers = quiet_release_host / "writers.lock"
    writers.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys\nf = open(sys.argv[1], 'a')\nfcntl.flock(f, fcntl.LOCK_SH)\n"
                               "print('held', flush=True)\nsys.stdin.read()", str(writers)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        assert "is live for all" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    finally:
        holder.communicate("")
    assert "write commands followed each other for 0s; new ones wait now for up to 20s" in capfd.readouterr().err  # then it asks them to wait
    assert not (home / ".cache" / "sm-promote-switch-pending").exists()


def test_an_older_release_is_never_installed_while_nothing_holds_the_swap(follower, monkeypatch, tmp_path):
    stable, clone, home, cand = follower
    monkeypatch.setenv("SM_RELEASE_STATE", str(tmp_path / "state"))
    open_core_window(home)
    newer = stable / "releases" / "v0.0.4"
    newer.mkdir()
    (newer / "release.json").write_text(json.dumps({"version": "0.0.4", "commit": cand}))
    (stable / "current").unlink()
    (stable / "current").symlink_to("releases/v0.0.4")
    api_get = fake_api(cand, repo=clone, releases=release_assets())
    calls: list = []
    with pytest.raises(rc.Refused, match=r"v0\.0\.3 is not newer than the live v0\.0\.4"):
        rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0)
    assert not (stable / "releases" / "v0.0.3").exists() and not (stable / "canary").exists()
    assert os.readlink(stable / "current") == "releases/v0.0.4" and not [c for c in calls if c[:2] == ("uv", "pip")]


def test_a_canary_that_is_no_longer_latest_is_dropped_not_swapped(follower):
    """Gate review of PR 63, finding 1: Latest is read again on every tick; a demoted, replaced or rejected release never swaps."""
    stable, clone, home, _cand = follower
    api_get = to_canary(follower, [])
    before = os.readlink(stable / "current")
    moved = lambda path: {"tag_name": "v0.0.4"} if path.endswith("releases/latest") else api_get(path)  # noqa: E731
    msg = rc.follow(stable, clone, home, fake_run([]), moved, fake_pypi(), fetcher(), now=T0 + 300)
    assert "is no longer Latest (v0.0.4)" in msg and not (stable / "canary").exists() and os.readlink(stable / "current") == before


def test_a_canary_whose_latest_cannot_be_read_waits_and_a_rejected_one_is_dropped(follower):
    stable, clone, home, _cand = follower
    api_get = to_canary(follower, [])

    def broken(path):
        if path.endswith("releases/latest"):
            raise rc.Refused("gh: HTTP 502")
        return api_get(path)

    assert "Latest cannot be read" in rc.follow(stable, clone, home, fake_run([]), broken, fake_pypi(), fetcher(), now=T0 + 300)
    assert os.readlink(stable / "canary") == "releases/v0.0.3"  # kept, no swap
    (stable / "rejected").mkdir()
    (stable / "rejected" / "v0.0.3").write_text("by hand\n")
    assert "was rejected here" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 400)
    assert not (stable / "canary").exists()


def test_a_tool_stall_after_the_swap_rolls_back_by_symlink(follower):
    stable, clone, home, _cand = follower
    (clone / "bin" / "rollback").write_text((BIN / "rollback").read_text())
    calls: list = []
    api_get = to_canary(follower, calls)
    before = os.readlink(stable / "current")
    old_sm = stable / before / "venv" / "bin" / "steuermaschine"  # bin/rollback's start check runs the release it switches to
    old_sm.parent.mkdir(parents=True)
    old_sm.write_text("#!/bin/sh\n[ \"$*\" = \"--format json self config\" ] && echo '{\"plugin_loaded\": true}'\n")
    old_sm.chmod(0o755)
    assert "is live for all" in rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0 + 300)
    (stable / "exits.log").write_text(f"{int(T0) + 400} v0.0.3 70\n")
    assert rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 500) == "v0.0.3 is live"  # one is no stall
    with (stable / "exits.log").open("a") as fh:
        fh.write(f"{int(T0) + 700} v0.0.3 70\n")
    with pytest.raises(rc.Alarm, match=r"ROLLED BACK to .*tool-stall alarm, 2 exit 70"):
        rc.follow(stable, clone, home, fake_run(calls), api_get, fake_pypi(), fetcher(), now=T0 + 800)
    assert os.readlink(stable / "current") == before and (stable / "rejected" / "v0.0.3").is_file()
    assert "was rejected here" in rc.follow(stable, clone, home, fake_run([]), api_get, fake_pypi(), fetcher(), now=T0 + 900)


@pytest.mark.parametrize("tag", ["../../escaped", "/etc/x", "v1.2.3/../../x", "--help", "", "v1.2", "v1.2.3rc1"])
def test_only_a_release_tag_can_be_rejected(tmp_path, tag):
    """TAG becomes a file name and an argument of gh; `../../escaped` was written beside the install."""
    stable = tmp_path / "install" / "stable"
    stable.mkdir(parents=True)
    calls = []
    with pytest.raises(rc.Refused, match="only a release tag"):
        rc.reject(stable, tag, "x", T0, lambda *a, **k: calls.append(a) or "")
    assert calls == [] and [p.name for p in stable.parent.iterdir()] == ["stable"] and list(stable.iterdir()) == []
    assert "is marked rejected" in rc.reject(stable, "v1.2.3", "x", T0, lambda *a, **k: "") and (stable / "rejected" / "v1.2.3").is_file()


@pytest.mark.parametrize("record", [{"tag": "../../escaped", "release": "v0.0.3"}, {"tag": "v0.0.3", "release": "../x"}, {"tag": "v0.0.4", "release": "v0.0.3"}])
def test_a_swap_record_that_names_no_release_starts_no_rollback(tmp_path, monkeypatch, record):
    stable = tmp_path / "stable"
    (stable / "releases" / "v0.0.3").mkdir(parents=True)
    (stable / "current").symlink_to("releases/v0.0.3")
    monkeypatch.setattr(rc, "tool_errors", lambda *a: [T0, T0 + 1])
    monkeypatch.setattr(rc.subprocess, "run", lambda *a, **k: pytest.fail("a rollback started"))
    (stable / "swapped.json").write_text(json.dumps({**record, "since": T0}))
    assert rc.watch_swap(stable, tmp_path, tmp_path, fake_run([]), T0 + 5) == ""


def test_the_stall_rule_counts_two_tool_errors_within_ten_minutes():
    assert not rc.stalled([]) and not rc.stalled([0.0]) and not rc.stalled([0.0, 601.0])
    assert rc.stalled([0.0, 600.0]) and rc.stalled([0.0, 1000.0, 1300.0])


@pytest.mark.parametrize("enabled,mode", [("false", "paused"), ("true", "review"), ("", "refuse"), ("off", "refuse")])
def test_the_gate_review_scope_skips_cleanly_only_on_an_explicit_false(tmp_path, enabled, mode):
    """`sm review paid off` sets CLAUDE_REVIEW=false: the scope says paused and the Gate review job is skipped (never red, no
    verdict); unset or a typo stays a refusal. PyYAML is a commitizen dependency the hosted test matrix leaves out."""
    yaml = pytest.importorskip("yaml")

    flow = yaml.safe_load((BIN.parent / ".github/workflows/gate-review.yml").read_text())
    script = flow["jobs"]["scope"]["steps"][0]["run"]
    out, summary = tmp_path / "out", tmp_path / "summary"
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary),
           "SENDER_TYPE": "User", "DRAFT": "false", "FORK": "false", "ENABLED": enabled}
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True)
    assert f"mode={mode}" in out.read_text().splitlines()
    judge = flow["jobs"]["gate-review"]
    assert "needs.scope.outputs.mode != 'paused'" in judge["if"] and "!cancelled()" in judge["if"]
    assert flow["jobs"]["model"]["if"] == "needs.scope.outputs.mode == 'review'"


# ----------------------------------------------------------------------------- 69jp7: a Sigstore outage retries the upload
def pypi_job() -> str:
    flow = (BIN.parent / ".github" / "workflows" / "release.yml").read_text()
    return flow[flow.index("\n  pypi:") : flow.index("\n  github-release:")]


def run_wait(tmp_path, answers):
    """The job's own wait script under bash, with a fake curl (ANSWERS as "rekor fulcio" lines, one per probe pair, the
    last one repeating) and a fake sleep that only records."""
    block = pypi_job().split("SIGSTORE_WAIT: |\n", 1)[1].split("\n    steps:", 1)[0]
    (tmp_path / "answers").write_text("".join(f"{a}\n" for a in answers))
    fakes = {
        "curl": 'url="${@: -1}"; n=$(cat count 2>/dev/null || echo 0); [[ $url == *rekor* ]] && n=$((n+1)) && echo $n > count\n'
        'line=$(sed -n "${n}p" answers); [[ -n $line ]] || line=$(tail -1 answers)\n'
        '[[ $url == *rekor* ]] && printf %s "${line% *}" || printf %s "${line#* }"\n',
        "sleep": 'echo "$1" >> sleeps\n',
    }
    for name, body in fakes.items():
        (tmp_path / name).write_text("#!/bin/bash\n" + body)
        (tmp_path / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    done = subprocess.run(["bash", "-c", textwrap.dedent(block), "sigstore-wait", "core retry 1"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    sleeps = tmp_path / "sleeps"
    return done.returncode, [int(x) for x in sleeps.read_text().split()] if sleeps.exists() else [], (tmp_path / "summary").read_text()


@pytest.mark.parametrize("answers", ["200 200", "400 000", "000 404"])
def test_a_failed_upload_without_a_sigstore_5xx_is_not_retried(tmp_path, answers):
    code, sleeps, text = run_wait(tmp_path, [answers])
    assert code == 3 and sleeps == [] and "no retry" in text


@pytest.mark.parametrize("down", ["500 200", "200 503"])
def test_a_rekor_or_fulcio_5xx_waits_with_backoff_then_retries_and_records_it(tmp_path, down):
    code, sleeps, text = run_wait(tmp_path, [down, down, down, "200 200"])
    assert code == 0 and sleeps == [15, 30, 60]
    assert "Sigstore outage" in text and "the upload runs again with attestations" in text


def test_an_outage_that_outlasts_the_budget_stays_failed(tmp_path):
    code, sleeps, text = run_wait(tmp_path, ["502 200"])
    assert code == 4 and sum(sleeps) <= 600 and "outlasted 600 s" in text


def test_the_pypi_job_retries_only_after_the_wait_step_and_fails_unless_the_upload_arrived():
    pypi = pypi_job()
    for key in ("core", "plugin"):
        assert f"if: steps.{key}_up.outcome == 'failure'" in pypi and f"if: steps.{key}_wait1.outcome == 'success'" in pypi
        assert f"if: steps.{key}_retry1.outcome == 'failure'" in pypi and f"if: steps.{key}_wait2.outcome == 'success'" in pypi
        outcomes = "${{ steps.KEY_up.outcome }} ${{ steps.KEY_retry1.outcome }} ${{ steps.KEY_retry2.outcome }}"
        assert outcomes.replace("KEY", key) in pypi
    assert pypi.count('bash -c "$SIGSTORE_WAIT"') == 4 and "actions/checkout" not in pypi


def noting_sm(stable: Path, rel: str, body: str) -> Path:
    """A release whose `steuermaschine` notes its arguments and release, then does BODY."""
    exe = stable / "releases" / rel / "venv" / "bin" / "steuermaschine"
    exe.parent.mkdir(parents=True)
    exe.write_text(f'#!/bin/sh\necho "{rel} $* $STEUERMASCHINE_PINNED" >> "{stable}/calls"\n{body}\n')
    exe.chmod(0o755)
    return exe.parents[2]


def follow_main(tmp_path, monkeypatch, capsys, body: str, outcome=None) -> tuple[int, str, str, list[str]]:
    stable = tmp_path / "stable"
    live = noting_sm(stable, "v0.0.2", body)
    noting_sm(stable, "v0.0.3", "exit 0")  # the canary: never used
    (stable / "current").symlink_to("releases/v0.0.2")
    (stable / "canary").symlink_to("releases/v0.0.3")
    monkeypatch.setenv("SM_STABLE", str(stable))

    def answer(*args):
        if outcome:
            raise outcome
        return "v0.0.2 is live"

    monkeypatch.setattr(rc, "follow", answer)
    code = rc.main(["follow"])
    said = capsys.readouterr()
    calls = (stable / "calls").read_text().splitlines()
    assert calls == [f"v0.0.2 work sync --unsent {live.resolve()}"]  # once, the live release
    return code, said.out, said.err, calls


@pytest.mark.parametrize("outcome, code", [(None, 0), (rc.Wait("w"), 75), (rc.Refused("r"), 1), (rc.Alarm("a"), 1)])
def test_every_follower_pass_sends_the_unsent_writes_with_the_live_release(tmp_path, monkeypatch, capsys, outcome, code):
    got, out, err, _ = follow_main(tmp_path, monkeypatch, capsys, "exit 0", outcome)
    assert got == code and out == ("" if outcome else "release_ci: v0.0.2 is live\n") and "tracker" not in err


@pytest.mark.parametrize("body, says", [
    ("echo 'sm: the push failed for ada@example.org' >&2; echo '  fix: x' >&2; exit 1", "exit 1): sm: the push failed for"),
    ("sleep 30", "did not end within"),
    ("echo 'No such option: --unsent' >&2; exit 2", ""),  # a live release from before the option
])
def test_a_sync_that_fails_hangs_or_is_unknown_leaves_the_followers_answer(tmp_path, monkeypatch, capsys, body, says):
    monkeypatch.setattr(rc, "SYNC_SECONDS", 2)
    code, out, err, _ = follow_main(tmp_path, monkeypatch, capsys, body)
    assert code == 0 and out == "release_ci: v0.0.2 is live\n" and "@example" not in err
    assert (says in err and len(err.splitlines()) == 1) if says else err == ""


def test_an_install_without_a_wheel_release_sends_nothing(tmp_path):
    assert rc.send_unsent(tmp_path) == ""
