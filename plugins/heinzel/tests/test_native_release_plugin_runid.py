"""heinzel-management-ovvg: `sm release plugin` binds to the run of its own dispatch.

It once stored only a dispatch time and adopted the newest release run of ANY plugin (tailscale's success reported as
google's after google's own run failed), and it never dispatched again. Now: the dispatch records its run ID, a rerun
follows only that ID, success needs the run's RELEASE_TAG, and a failed run is dispatched again only with --redispatch.
"""

import base64
import json
import re
import subprocess

import pytest

from steuermaschine_heinzel.native.queue_lib import edge, hzlib

SHA, MOVED = "a" * 40, "b" * 40
GOOGLE, TAILSCALE, AGAIN = 43486690355, 43487675727, 43490000001
WORKFLOW = ".github/workflows/release.yml"


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeGh:
    """The GitHub replies the plugin release reads; every call is kept."""

    def __init__(self):
        self.calls, self.runs, self.tags, self.dispatch_ids = [], {}, {}, [GOOGLE]
        self.on_rerun, self.main, self.rerun_code, self.rerun_finishes = lambda: None, SHA, 0, None  # main's head; the rerun answer; what the rerun ends as
        self.tag_at = None  # the commit the plugin tag already names, None: no tag
        self.listed = [{"databaseId": TAILSCALE, "status": "completed", "conclusion": "success", "createdAt": "2099-01-01T00:00:00Z",
                        "headSha": SHA, "displayTitle": "Release one plugin", "attempt": 1, "event": "workflow_dispatch"}]

    def run(self, run_id, status="in_progress", conclusion=None, tag=None, head=SHA):
        self.runs[run_id] = {"id": run_id, "path": WORKFLOW, "event": "workflow_dispatch", "head_sha": head, "status": status,
                             "conclusion": conclusion, "created_at": "2026-11-13T18:51:44Z", "display_title": "Release one plugin", "run_attempt": 1}
        if tag:
            self.tags[run_id] = tag

    def __call__(self, *a):
        self.calls.append(a)
        toml = base64.b64encode(b'[project]\nname = "heinzel-google"\nversion = "0.9.4"\n').decode()
        if "contents/" in a[1]:
            return 0, toml
        if a[1].endswith("/commits/main"):
            return 0, self.main + "\n"
        if a[:2] == ("run", "rerun"):
            if self.rerun_code == 0 and self.rerun_finishes:
                run_id, conclusion, tag = self.rerun_finishes
                self.run(run_id, "completed", conclusion, tag, head=MOVED)
                self.runs[run_id]["run_attempt"] = 2
                self.on_rerun()
            return self.rerun_code, "" if self.rerun_code == 0 else "HTTP 410: artifact expired"
        if a[:3] == ("api", "-X", "POST"):
            run_id = self.dispatch_ids.pop(0)
            self.run(run_id, head=MOVED)
            return 0, json.dumps({"workflow_run_id": run_id, "run_url": "u", "html_url": "h"})
        if a[0] == "api" and a[1].endswith("/jobs"):
            run_id = int(a[1].split("/")[-2])
            tagged = run_id in self.tags
            return 0, json.dumps({"jobs": [{"id": run_id * 10, "name": "build", "conclusion": "success"},
                                           {"id": run_id * 10 + 1, "name": "publish", "conclusion": "success" if tagged else "skipped"}]})
        if a[0] == "api" and "/actions/runs/" in a[1]:
            run_id = int(a[1].rsplit("/", 1)[1])
            return (0, json.dumps(self.runs[run_id])) if run_id in self.runs else (1, "")
        if a[:2] == ("run", "view"):
            run_id = int(a[a.index("--job") + 1]) // 10
            return 0, f"publish\tPublish\t2026-11-13T18:59:39.1961713Z   RELEASE_TAG: {self.tags[run_id]}\n"
        if a[0] == "api" and "/git/matching-refs/tags/" in a[1]:
            return 0, "1" if self.tag_at else "0"
        if a[0] == "api" and "/commits/heinzel-google/v" in a[1]:
            return 0, (self.tag_at or "") + "\n"
        if a[:2] == ("run", "list"):
            return 0, json.dumps(self.listed)
        return 1, ""

    def dispatched(self):
        return [c for c in self.calls if c[:3] == ("api", "-X", "POST")]


@pytest.fixture
def rel(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HZ_RELEASE_FLOW_DIR", str(tmp_path / "flow"))
    monkeypatch.setattr(hzlib, "_gh_process", lambda *a, **_: subprocess.CompletedProcess(a, 1, "", ""))
    module = edge.fresh(edge.module_of("hz-release"))
    module.clock, module.fake = Clock(), FakeGh()
    monkeypatch.setattr(module, "time", module.clock)
    monkeypatch.setattr(module.hzlib, "sleep", module.clock.sleep)
    monkeypatch.setattr(module.hzlib, "gh", module.fake)
    module.said = []
    monkeypatch.setattr(module.hzlib, "say", lambda text, *a, **k: module.said.append(text))
    module.pypi = [False]
    monkeypatch.setattr(module, "pypi_has", lambda *a: module.pypi[0])
    (tmp_path / ".cache").mkdir()
    return module


def receipt(rel):
    return json.loads(rel.plugin_receipt().read_text())


def finish_after(rel, run_id, conclusion, tag):
    """The run ends after one poll; PyPI has the version exactly when the run published it."""
    def sleep(seconds):
        rel.clock.sleep(seconds)
        rel.fake.run(run_id, "completed", conclusion, tag, head=MOVED)
        rel.pypi[0] = conclusion == "success"
    rel.hzlib.sleep = sleep


def test_the_dispatch_records_its_run_id_and_the_head_the_run_took(rel):
    finish_after(rel, GOOGLE, "success", "heinzel-google/v0.9.4")
    assert rel.release_plugin("google", 3600, redispatch=True) == 0
    data = receipt(rel)
    assert data["plugin-heinzel-google-0.9.4_run_id"] == GOOGLE
    assert data["plugin-heinzel-google-0.9.4_dispatch"]["sha"] == MOVED
    assert data["plugin-heinzel-google-0.9.4_dispatch"]["inputs"] == {"plugin": "heinzel-google", "publish": "true", "registry": "pypi"}
    [post] = rel.fake.dispatched()
    assert "inputs[plugin]=heinzel-google" in post and "X-GitHub-Api-Version: 2026-03-10" in post
    assert "return_run_details=true" not in post  # API version 2026-03-10 drops it and names the run by itself
    assert rel.said[-1] == f"RELEASED heinzel-google 0.9.4, verified on PyPI (run {GOOGLE}, heinzel-google/v0.9.4)"


def test_a_resume_follows_only_the_recorded_run_never_the_newest_of_another_plugin(rel):
    finish_after(rel, GOOGLE, "failure", None)
    with pytest.raises(rel.Stop, match=rf"run {GOOGLE} ended failure"):
        rel.release_plugin("google", 3600, redispatch=True)
    rel.fake.calls.clear()
    with pytest.raises(rel.Stop, match=rf"run {GOOGLE} ended failure .*--redispatch"):
        rel.release_plugin("google", 3600)
    assert not any(c[:2] == ("run", "list") for c in rel.fake.calls)  # no newest-runs window is looked at
    assert not any(str(TAILSCALE) in " ".join(c) for c in rel.fake.calls)
    assert not rel.fake.dispatched()


def test_without_redispatch_it_only_reads_ci_publishes_on_merge(rel):
    """Owner 2026-11-22: the plugins CI publishes a bump on merge; the command is a status, --redispatch the re-run."""
    assert rel.release_plugin("google", 3600) == 0  # a status with exit 0, not a stop (finding 6 of PR 70)
    assert re.search(r"heinzel-google 0\.9\.4 is not on PyPI yet: the plugins CI publishes it .*--redispatch", "\n".join(rel.said))
    assert not rel.fake.dispatched() and not rel.plugin_receipt().exists()


def test_a_time_only_stamp_adopts_no_run_and_dispatches_nothing(rel):
    rel.plugin_receipt().write_text(json.dumps({"plugin-heinzel-google-0.9.4": "2026-11-13T18:51:37Z"}))
    with pytest.raises(rel.Stop, match=r"only a dispatch time .* no other run is adopted"):
        rel.release_plugin("google", 3600)
    assert not rel.fake.dispatched() and not any(c[:2] == ("run", "list") for c in rel.fake.calls)


def test_success_needs_the_runs_release_tag_to_be_this_plugin_and_version(rel):
    finish_after(rel, GOOGLE, "success", "heinzel-tailscale/v0.9.7")
    with pytest.raises(rel.Stop, match=rf"recorded release run {GOOGLE} released heinzel-tailscale/v0\.9\.7, not heinzel-google/v0\.9\.4"):
        rel.release_plugin("google", 3600, redispatch=True)
    assert not any(line.startswith("RELEASED") for line in rel.said)


def test_success_without_a_readable_release_tag_stops(rel):
    finish_after(rel, GOOGLE, "success", None)
    with pytest.raises(rel.Stop, match=r"released no readable RELEASE_TAG"):
        rel.release_plugin("google", 3600, redispatch=True)


def test_a_failed_run_is_dispatched_again_only_with_redispatch(rel):
    finish_after(rel, GOOGLE, "failure", None)
    with pytest.raises(rel.Stop):
        rel.release_plugin("google", 3600, redispatch=True)
    rel.fake.dispatch_ids.append(AGAIN)
    finish_after(rel, AGAIN, "success", "heinzel-google/v0.9.4")
    assert rel.release_plugin("google", 3600, redispatch=True) == 0
    data = receipt(rel)
    assert data["plugin-heinzel-google-0.9.4_run_id"] == AGAIN
    assert [r["run"] for r in data["plugin-heinzel-google-0.9.4_replaced"]] == [GOOGLE]
    assert len(rel.fake.dispatched()) == 2


def test_redispatch_refuses_while_the_recorded_run_is_active(rel):
    rel.fake.run(GOOGLE, head=MOVED)
    rel.plugin_receipt().write_text(json.dumps({
        "plugin-heinzel-google-0.9.4": "2026-11-13T18:51:37Z", "plugin-heinzel-google-0.9.4_run_id": GOOGLE,
        "plugin-heinzel-google-0.9.4_dispatch": {"repo": rel.PLUGINS, "workflow": "release.yml", "ref": "main", "sha": MOVED,
                                                 "event": "workflow_dispatch", "inputs": {}}}))
    with pytest.raises(rel.Stop, match=r"--redispatch refused: .* not completed"):
        rel.release_plugin("google", 3600, redispatch=True)
    assert not rel.fake.dispatched()


UNBOUND_DISPATCH = {"repo": "x", "workflow": "release.yml", "ref": "main", "sha": SHA, "event": "workflow_dispatch", "inputs": {}}


@pytest.mark.parametrize("stamp", [{"plugin-heinzel-google-0.9.4_dispatch": UNBOUND_DISPATCH}, {"plugin-heinzel-google-0.9.4": "2026-11-13T18:51:37Z"}])
def test_redispatch_without_a_recorded_run_id_refuses_while_a_release_run_is_active(rel, stamp):
    """Bead zbu9: with no run ID the old run cannot be checked by ID; any active release run may be it, so nothing is dispatched."""
    rel.plugin_receipt().write_text(json.dumps(stamp))
    rel.fake.listed = [*rel.fake.listed, {"databaseId": AGAIN, "status": "in_progress"}]
    with pytest.raises(rel.Stop, match=rf"--redispatch refused: .* not completed: sm ci watch {AGAIN}"):
        rel.release_plugin("google", 3600, redispatch=True)
    rel.fake.listed = "unreadable"
    with pytest.raises(rel.Stop, match=r"--redispatch refused: no run ID is recorded .* unreadable"):
        rel.release_plugin("google", 3600, redispatch=True)
    assert not rel.fake.dispatched()


def test_redispatch_without_a_recorded_run_id_dispatches_when_no_release_run_is_active(rel):
    rel.plugin_receipt().write_text(json.dumps({"plugin-heinzel-google-0.9.4_dispatch": UNBOUND_DISPATCH}))
    finish_after(rel, GOOGLE, "success", "heinzel-google/v0.9.4")
    assert rel.release_plugin("google", 3600, redispatch=True) == 0
    assert len(rel.fake.dispatched()) == 1 and any(c[:2] == ("run", "list") for c in rel.fake.calls)


def test_a_time_only_stamp_dispatches_with_redispatch(rel):
    rel.plugin_receipt().write_text(json.dumps({"plugin-heinzel-google-0.9.4": "2026-11-13T18:51:37Z"}))
    finish_after(rel, GOOGLE, "success", "heinzel-google/v0.9.4")
    assert rel.main(["--plugin", "google", "--redispatch"]) == 0
    assert receipt(rel)["plugin-heinzel-google-0.9.4_run_id"] == GOOGLE


def test_redispatch_goes_only_with_plugin(rel):
    with pytest.raises(SystemExit) as stop:
        rel.main(["0.9.41", "--redispatch"])
    assert stop.value.code == 2


def test_a_dispatch_reply_without_a_run_id_adopts_no_run(rel):
    real = rel.fake.__call__

    def no_details(*a):
        if a[:3] == ("api", "-X", "POST"):
            rel.fake.calls.append(a)
            return 0, ""  # 204: no run details
        return real(*a)
    rel.hzlib.gh = no_details
    with pytest.raises(rel.Stop, match=r"GitHub named no run ID .* no run is adopted"):
        rel.release_plugin("google", 3600, redispatch=True)
    data = receipt(rel)
    assert data["plugin-heinzel-google-0.9.4_run_id"] is None and data["plugin-heinzel-google-0.9.4_dispatch"]["sha"] == SHA
    with pytest.raises(rel.Stop, match=r"GitHub named no run ID"):  # a rerun still adopts the listed tailscale run never
        rel.release_plugin("google", 3600)
    assert not any(c[:2] == ("run", "list") for c in rel.fake.calls)
    rel.hzlib.gh = rel.fake
    finish_after(rel, GOOGLE, "success", "heinzel-google/v0.9.4")
    assert rel.release_plugin("google", 3600, redispatch=True) == 0


def published_under_another_tag(rel):
    """heinzel-management-46tk: on PyPI, and the recorded run released something else."""
    finish_after(rel, GOOGLE, "success", "heinzel-tailscale/v0.9.7")


def test_a_recent_run_that_released_the_tag_replaces_the_recorded_one(rel):
    published_under_another_tag(rel)
    rel.fake.tags[AGAIN] = "heinzel-google/v0.9.4"
    rel.fake.listed = [{"databaseId": AGAIN, "status": "completed"}, *rel.fake.listed]
    assert rel.release_plugin("google", 3600, redispatch=True) == 0
    data = receipt(rel)
    assert data["plugin-heinzel-google-0.9.4_run_id"] == AGAIN and data["plugin-heinzel-google-0.9.4_adopted"]["was"] == GOOGLE
    assert rel.said[-1] == f"RELEASED heinzel-google 0.9.4, verified on PyPI (run {AGAIN}, heinzel-google/v0.9.4)"
    assert len(rel.fake.dispatched()) == 1
    assert rel.release_plugin("google", 3600) == 0  # and it stays recorded


def test_without_such_a_run_the_stop_names_the_way_on_and_forget_run_takes_it(rel):
    published_under_another_tag(rel)
    with pytest.raises(rel.Stop, match=r"sm release verify --package heinzel-google 0\.9\.4 --surface pypi.*sm release plugin google --forget-run"):
        rel.release_plugin("google", 3600, redispatch=True)
    assert receipt(rel)["plugin-heinzel-google-0.9.4_run_id"] == GOOGLE
    assert rel.main(["--plugin", "google", "--forget-run"]) == 0
    data = receipt(rel)
    assert data["plugin-heinzel-google-0.9.4_run_id"] is None and data["plugin-heinzel-google-0.9.4_forgotten"]["run"] == GOOGLE
    assert rel.release_plugin("google", 3600) == 0 and rel.said[-1] == "RELEASED heinzel-google 0.9.4, verified on PyPI"
    assert len(rel.fake.dispatched()) == 1


def test_forget_run_refuses_a_version_that_is_not_on_pypi_or_has_no_run(rel):
    finish_after(rel, GOOGLE, "failure", None)
    with pytest.raises(rel.Stop):
        rel.release_plugin("google", 3600, redispatch=True)
    with pytest.raises(rel.Stop, match=r"--forget-run refused: .* not on PyPI"):
        rel.release_plugin("google", 3600, forget_run=True)
    assert receipt(rel)["plugin-heinzel-google-0.9.4_run_id"] == GOOGLE
    rel.plugin_receipt().unlink()
    rel.pypi[0] = True
    with pytest.raises(rel.Stop, match=r"no run is recorded"):
        rel.release_plugin("google", 3600, forget_run=True)
    with pytest.raises(SystemExit):
        rel.main(["--plugin", "google", "--forget-run", "--redispatch"])


def log_replies(rel, monkeypatch, replies):
    """Make the publish job log answer with REPLIES in turn (the last one repeats); returns the list of log reads."""
    reads, base = [], rel.fake

    def gh(*a):
        if a[:2] == ("run", "view"):
            reads.append(a)
            return replies[min(len(reads), len(replies)) - 1]
        return base(*a)

    monkeypatch.setattr(rel.hzlib, "gh", gh)
    return reads


def test_a_log_served_at_once_is_read_once(rel, monkeypatch):
    rel.fake.run(GOOGLE, "completed", "success", "heinzel-google/v0.9.4")
    reads = log_replies(rel, monkeypatch, [(0, "x RELEASE_TAG: heinzel-google/v0.9.4\n")])
    assert rel.plugin_run_tag(GOOGLE) == "heinzel-google/v0.9.4"
    assert len(reads) == 1


def test_a_log_served_on_the_third_try_is_read(rel, monkeypatch):
    rel.fake.run(GOOGLE, "completed", "success", "heinzel-google/v0.9.4")
    reads = log_replies(rel, monkeypatch, [(1, "log not found"), (0, ""), (0, "x RELEASE_TAG: heinzel-google/v0.9.4\n")])
    start = rel.clock.now
    assert rel.plugin_run_tag(GOOGLE) == "heinzel-google/v0.9.4"
    assert len(reads) == 3 and 0 < rel.clock.now - start <= 60


def test_a_log_never_served_stops_after_a_bounded_wait(rel, monkeypatch):
    rel.fake.run(GOOGLE, "completed", "success", "heinzel-google/v0.9.4")
    reads = log_replies(rel, monkeypatch, [(1, "log not found")])
    start = rel.clock.now
    assert rel.plugin_run_tag(GOOGLE) is None
    assert len(reads) == rel.LOG_TRIES and rel.clock.now - start <= 60


def test_any_other_error_or_a_log_without_the_tag_is_not_retried(rel, monkeypatch):
    rel.fake.run(GOOGLE, "completed", "success", "heinzel-google/v0.9.4")
    reads = log_replies(rel, monkeypatch, [(1, "HTTP 403: forbidden")])
    assert rel.plugin_run_tag(GOOGLE) is None and len(reads) == 1
    reads = log_replies(rel, monkeypatch, [(0, "some log without the tag\n")])
    assert rel.plugin_run_tag(GOOGLE) is None and len(reads) == 1


def _upload_disabled(rel):
    """Run 1 ends failure after publish() created the tag (PyPI answered 403 'New uploads are temporarily disabled')."""
    finish_after(rel, GOOGLE, "failure", None)
    with pytest.raises(rel.Stop, match=rf"run {GOOGLE} ended failure"):
        rel.release_plugin("google", 3600, redispatch=True)
    rel.fake.dispatch_ids.append(AGAIN)
    rel.fake.calls.clear()


def test_redispatch_after_403_with_main_moved_resumes_the_original_run(rel):
    _upload_disabled(rel)
    rel.fake.tag_at = MOVED  # the tag sits at the commit run GOOGLE built; main (SHA) moved on
    rel.fake.rerun_finishes = (GOOGLE, "success", "heinzel-google/v0.9.4")
    rel.fake.on_rerun = lambda: rel.pypi.__setitem__(0, True)  # the republished upload reaches PyPI
    assert rel.release_plugin("google", 3600, redispatch=True) == 0
    assert not rel.fake.dispatched()  # nothing rebuilt: the original artifact is published
    assert [c for c in rel.fake.calls if c[:2] == ("run", "rerun")] == [("run", "rerun", str(GOOGLE), "--failed", "-R", rel.PLUGINS)]
    assert rel.state()["plugin-heinzel-google-0.9.4_resumed"]["run"] == GOOGLE


def test_resume_refused_rerun_stops_and_dispatches_nothing(rel):
    _upload_disabled(rel)
    rel.fake.tag_at, rel.fake.rerun_code = MOVED, 1  # artifact expired
    with pytest.raises(rel.Stop, match="artifact may have expired"):
        rel.release_plugin("google", 3600, redispatch=True)
    assert not rel.fake.dispatched()


def test_redispatch_with_the_tag_at_another_commit_than_the_run_built_refuses(rel):
    _upload_disabled(rel)
    rel.fake.tag_at = "c" * 40  # no recorded run built the tagged commit
    with pytest.raises(rel.Stop, match="no recorded release run built ccccccccc"):
        rel.release_plugin("google", 3600, redispatch=True)
    assert not rel.fake.dispatched() and not [c for c in rel.fake.calls if c[:2] == ("run", "rerun")]


def test_redispatch_after_403_with_main_at_the_tagged_commit_dispatches_once(rel):
    _upload_disabled(rel)
    rel.fake.tag_at = SHA  # the tag is at main's head: the build is the tagged commit
    finish_after(rel, AGAIN, "success", "heinzel-google/v0.9.4")
    assert rel.release_plugin("google", 3600, redispatch=True) == 0
    assert len(rel.fake.dispatched()) == 1


def test_redispatch_stops_when_the_tag_cannot_be_read(rel):
    _upload_disabled(rel)
    real = rel.fake.__call__
    rel.hzlib.gh = lambda *a: (1, "HTTP 403") if "/git/matching-refs/" in a[1] else real(*a)
    with pytest.raises(rel.Stop, match="cannot read whether the tag"):
        rel.release_plugin("google", 3600, redispatch=True)
    assert not rel.fake.dispatched()
