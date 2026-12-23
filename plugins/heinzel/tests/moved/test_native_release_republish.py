"""`sm release resume X.Y.ZrcN --republish --reason R` (review F5 of the untagged replace-tag): the candidate is tagged, its
Publish failed and no surface has it. The run that made the tag runs its failed jobs again; the tag never changes. The fake
answers `gh` itself, so the real observation (recovery_preflight.verify_republish) decides in every test."""

import json

import pytest
import release_rows

from steuermaschine_heinzel.native.release_lib import republish as rp

V, TAG = "1.2.4rc3", "v1.2.4rc3"
OBJ, COMMIT, OTHER = "1" * 40, "2" * 40, "9" * 40
RUN = 50840431791
REASON = "the notary service was down; it answers again"
NOT_FOUND = (1, json.dumps({"message": "Not Found", "status": "404"}))


class World:
    def __init__(self, core, plugins):
        self.core, self.plugins = core, plugins
        self.tag = (OBJ, "tag", COMMIT)
        self.releases, self.pypi, self.tails, self.active, self.others = [], "absent", [], [], []
        owner = {"full_name": core}
        self.run = {"id": RUN, "run_attempt": 1, "path": ".github/workflows/release-tag.yml", "head_branch": "main", "head_sha": COMMIT, "repository": owner,
                    "head_repository": owner, "status": "completed", "conclusion": "failure", "event": "push"}
        self.jobs = {1: [("Tag the release", "success"), ("publish / Sign and notarize", "failure"), ("publish / Build and publish", "skipped")]}
        self.rerun_code, self.rerun_starts, self.outcome = 0, True, "success"  # what the requested attempt does
        self.published_when_red = False
        self.polls, self.posts, self.broken = 0, [], None

    def gh(self, *a):
        path = next((x for x in a[1:] if x.startswith(("repos/", "graphql"))), "")
        if self.broken and self.broken in " ".join(a):
            return 1, "HTTP 502"
        if a[:3] == ("api", "--method", "POST"):
            assert path == f"repos/{self.core}/actions/runs/{RUN}/rerun-failed-jobs"
            self.posts.append(self.run["run_attempt"])
            if self.rerun_starts:
                attempt = self.run["run_attempt"] + 1
                self.run.update(run_attempt=attempt, status="in_progress", conclusion=None)
                self.jobs[attempt] = [("publish / Sign and notarize", "failure" if self.outcome == "failure" else "success")]
                self.polls = 0
            return self.rerun_code, "run cannot be rerun" if self.rerun_code else ""
        if release_rows.asks_releases(path, a) and "--jq" not in a:
            found = release_rows.answer(self.releases, a[1:])
            return NOT_FOUND if found is None else (0, json.dumps(found))
        if path == "graphql":
            ref = {"target": {"__typename": "Tag", "name": TAG, "oid": self.tag[0], "target": {"__typename": "Commit", "oid": self.tag[2]}}}
            both = {"viewerPermission": "WRITE"}
            return 0, json.dumps({"data": {"core": both | {"nameWithOwner": self.core, "release": {"id": "x"} if self.releases else None, "ref": ref},
                                           "plugins": both | {"nameWithOwner": self.plugins, "release": None, "ref": None}}})
        if a[:2] == ("run", "list"):
            return 0, json.dumps(self.tails)
        assert a[0] == "api", a
        found = self.read(path.removeprefix(f"repos/{self.core}/"))
        return NOT_FOUND if found is None else (0, found if isinstance(found, str) else json.dumps(found))

    def read(self, path):
        def page(key, rows):
            return {"total_count": len(rows), key: rows}

        if path == f"git/ref/tags/{TAG}":
            return {"object": {"sha": self.tag[0], "type": self.tag[1]}} if self.tag[0] else None
        if path == f"git/tags/{self.tag[0]}":
            return {"object": {"type": "commit", "sha": self.tag[2]}}
        if path == f"releases/tags/{TAG}":  # with --jq .draft
            return "false\n" if any(not row["draft"] for row in self.releases) else None
        if path == f"actions/runs/{RUN}":
            self.polls += 1
            if self.run["status"] == "in_progress" and self.polls > 2:
                self.run.update(status="completed", conclusion=self.outcome)
                if self.outcome == "success" or self.published_when_red:
                    self.releases = [{"id": 7, "tag_name": TAG, "draft": False}]
            return self.run
        if path.startswith(f"actions/workflows/release-tag.yml/runs?head_sha={COMMIT}"):
            return page("workflow_runs", [self.run, *self.others])
        if path.startswith(f"actions/runs/{RUN}/attempts/"):
            return page("jobs", [{"id": n, "name": name, "conclusion": end} for n, (name, end) in enumerate(self.jobs[int(path.split("/")[4])], 1)])
        if path.startswith("actions/runs/99/attempts/1/jobs"):
            return page("jobs", [{"id": 1, "name": "publish / Build and publish", "conclusion": "skipped"}])
        if path == "branches/main":
            return {"name": "main", "protected": True, "commit": {"sha": COMMIT}}
        if path.startswith("compare/"):
            return {"status": "identical", "merge_base_commit": {"sha": COMMIT}}
        if "actions/runs?status=" in path:
            return page("workflow_runs", self.active if "status=queued" in path and self.plugins not in path else [])
        if path.startswith("actions/workflows/acceptance.yml/runs"):
            return page("workflow_runs", [])
        raise AssertionError(path)

    def ghj(self, *a, default=None):
        code, out = self.gh(*a)
        return default if code else json.loads(out)


@pytest.fixture
def rel(tool, home, monkeypatch):
    r = tool("hz-release")
    w = r.world = World(r.CORE, r.PLUGINS)
    r.seen = []
    monkeypatch.setattr(r.hzlib, "gh", w.gh)
    monkeypatch.setattr(r.hzlib, "ghj", w.ghj)
    monkeypatch.setattr(r.hzlib, "sleep", lambda seconds: None)
    monkeypatch.setattr(r, "rejection_guard", lambda version: None)
    monkeypatch.setattr(r, "approve_signing", lambda tag: r.seen.append("signing"))
    monkeypatch.setattr(r, "release_producer_ready", lambda tag: r.seen.append(("manifest", w.run["run_attempt"])) or True)
    monkeypatch.setattr(r, "release_core", lambda version, intro, timeout, snapshot, **k: r.seen.append(("tail", version, snapshot)) or 0)

    def pypi(version):
        if w.pypi != "absent":
            raise r.Stop(f"drop refused: heinzel {version} is on PyPI" if w.pypi == "there" else f"drop refused: cannot prove {version} is absent")

    monkeypatch.setattr(r, "verify_drop_unpublished_on_pypi", pypi)
    r.remember(version=V)
    return r


def again(rel, *extra):
    return rel.main([V, "--republish", "--reason", REASON, *extra])


def test_the_failed_publish_runs_again_on_the_same_tag_and_the_tail_continues(rel, capsys):
    assert again(rel, "--snapshot-acceptance") == 0
    record = rel.state()[rp.FIELD]
    assert rel.world.posts == [1], "one request, for the original run"
    assert (record["run"], record["attempt"], record["published_by"], record["tag_object"], record["commit"], record["reason"]) == (RUN, 1, 2, OBJ, COMMIT, REASON)
    assert "signing" in rel.seen and rel.seen[-2:] == [("manifest", 2), ("tail", V, True)]
    assert "published by attempt 2 of its own Release tag run" in capsys.readouterr().out
    assert again(rel) == 0 and rel.world.posts == [1], "the same command after success only continues the tail"
    assert rel.seen[-1] == ("tail", V, False)


def test_replace_tag_names_this_route_for_a_tagged_candidate(rel, capsys):
    rel.remember(release_pr_opened={"pr": 5, "head": OTHER, "at": "2026-12-11T02:17:43Z"})
    assert rel.main([V, "--replace-tag", "--reason", REASON]) == 1
    assert f"sm release resume {V} --republish --reason REASON" in capsys.readouterr().err
    assert rel.world.posts == [] and "tag_replacement" not in rel.state()


@pytest.mark.parametrize("change, said", [
    (lambda w: w.releases.append({"id": 7, "tag_name": TAG, "draft": False}), "is a public GitHub release already"),
    (lambda w: w.releases.append({"id": 7, "tag_name": TAG, "draft": True}), "Delete only the draft, never the tag: gh api -X DELETE repos/"),
    (lambda w: w.releases.append({"id": 7, "tag_name": TAG, "draft": True, "published_at": "2026-12-22T07:21:58Z"}), "people have its files, so delete nothing of it"),
    (lambda w: w.releases.append({"id": 7, "tag_name": TAG, "draft": True, "assets": [{"name": "acceptance.json"}]}), "people have its files, so delete nothing of it"),
    (lambda w: setattr(w, "pypi", "there"), "is on PyPI without a public GitHub release"),
    (lambda w: setattr(w, "pypi", "unknown"), "cannot prove heinzel 1.2.4rc3 is absent from PyPI"),
    (lambda w: w.tails.append({"databaseId": 1, "displayTitle": f"Release tail {TAG}"}), "has a release tail run but no public release"),
    (lambda w: setattr(w, "tag", ("", "", "")), "--replace-tag --reason REASON"),
    (lambda w: setattr(w, "tag", (COMMIT, "commit", COMMIT)), "lightweight tag"),
    (lambda w: w.run.update(run_attempt=3) or w.jobs.update({2: [], 3: w.jobs[1]}), "used its 3 attempts"),
    (lambda w: w.run.update(conclusion="success"), "0 running or failed Release tag runs"),
    (lambda w: w.run.update(conclusion="startup_failure"), "0 running or failed Release tag runs"),
    (lambda w: w.others.append(w.run | {"id": 98}), "By hand: fix the cause, then gh run rerun"),
    (lambda w: w.run.update(head_branch="topic"), "not the ended protected-main Release tag run"),
    (lambda w: w.run.update(event="pull_request"), "not the ended protected-main Release tag run"),
    (lambda w: w.jobs.update({1: [("Tag the release", "failure"), ("publish / Build", "failure")]}), "did not make the tag"),
    (lambda w: w.jobs.update({1: [("Tag the release", "success"), ("publish / Build", "success")]}), "no Publish job"),
    (lambda w: w.active.append({"id": 4, "path": ".github/workflows/pypi.yml", "head_branch": TAG, "display_title": "PyPI"}), "active"),
])
def test_anything_else_is_refused_with_its_next_step_and_nothing_runs(rel, capsys, change, said):
    change(rel.world)
    assert again(rel) == 1
    assert said in capsys.readouterr().err
    assert rel.world.posts == [] and rp.FIELD not in rel.state() and rel.seen == []


@pytest.mark.parametrize("part", [f"git/ref/tags/{TAG}", f"git/tags/{OBJ}", "{ databaseId }", "run list", "release-tag.yml/runs", "graphql",
                                  "attempts/1/jobs", "branches/main", "compare/", "runs?status=waiting", "acceptance.yml/runs"])
def test_every_unreadable_answer_refuses(rel, part):
    rel.world.broken = part
    assert again(rel) == 1
    assert rel.world.posts == [] and rp.FIELD not in rel.state() and rel.seen == []


def test_a_no_op_run_beside_the_producer_does_not_block(rel):
    rel.world.others.append(rel.world.run | {"id": 99, "event": "workflow_dispatch", "conclusion": "skipped"})
    assert again(rel) == 0 and rel.world.posts == [1]


def test_a_tag_that_moves_while_the_attempt_runs_never_reaches_the_tail(rel, monkeypatch, capsys):
    monkeypatch.setattr(rel, "approve_signing", lambda tag: setattr(rel.world, "tag", (OTHER, "tag", OTHER)))
    assert again(rel) == 1
    assert "no longer the recorded tag object" in capsys.readouterr().err and rel.seen == []
    assert "done" not in rel.state()[rp.FIELD]


def test_a_second_failure_says_what_is_left_and_the_last_attempt_gives_up(rel, capsys):
    rel.world.outcome = "failure"
    assert again(rel) == 1
    assert "(1 attempt left)" in capsys.readouterr().err
    assert again(rel) == 1
    text = capsys.readouterr().err
    assert "No attempt is left" in text and "--absorb" in text
    assert rel.world.posts == [1, 2] and [e["attempt"] for e in rel.state()[rp.FIELD]["earlier"]] == [1]
    assert again(rel) == 1 and rel.world.posts == [1, 2], "Core signs at most three attempts"
    assert ("tail", V, False) not in rel.seen


def test_a_stop_while_the_attempt_runs_follows_it_without_a_second_request(rel):
    assert again(rel, "--timeout", "0") == 1
    assert rel.world.posts == [1] and rel.state()[rp.FIELD]["attempt"] == 1
    assert again(rel) == 0 and rel.world.posts == [1]


def test_an_attempt_someone_else_started_is_followed_never_requested(rel):
    rel.world.run.update(run_attempt=2, status="in_progress", conclusion=None)
    assert again(rel) == 0
    assert rel.world.posts == [] and rel.state()[rp.FIELD]["requested"] is False and rel.state()[rp.FIELD]["published_by"] == 2


def test_a_refused_request_starts_nothing_and_can_be_repeated(rel, capsys):
    rel.world.rerun_code, rel.world.rerun_starts = 1, False
    assert again(rel) == 1
    assert "GitHub refused to rerun" in capsys.readouterr().err
    rel.world.rerun_code, rel.world.rerun_starts = 0, True
    assert again(rel) == 0 and rel.state()[rp.FIELD]["earlier"] == []


def test_an_error_answer_to_a_request_that_was_taken_is_read_back(rel):
    rel.world.rerun_code = 1
    assert again(rel) == 0 and rel.world.posts == [1]


def test_a_request_that_never_shows_stops(rel, capsys):
    rel.world.rerun_starts = False
    assert again(rel) == 1
    assert "not visible yet" in capsys.readouterr().err


def test_a_release_published_by_an_attempt_that_failed_later_points_to_its_tail(rel, capsys):
    rel.world.outcome, rel.world.published_when_red = "failure", True
    assert again(rel) == 1
    assert "is published, but" in capsys.readouterr().err and ("tail", V, False) not in rel.seen


def test_a_passed_run_without_the_producer_manifest_stops(rel, monkeypatch, capsys):
    monkeypatch.setattr(rel, "release_producer_ready", lambda tag: False)
    assert again(rel) == 1
    assert "not published with its producer manifest" in capsys.readouterr().err


@pytest.mark.parametrize("record", ["x", {"run": 1}, {"run": RUN, "attempt": "1", "tag_object": OBJ, "commit": COMMIT}])
def test_a_malformed_record_is_preserved(rel, record, capsys):
    rel.remember(**{rp.FIELD: record})
    assert again(rel) == 1
    assert "malformed" in capsys.readouterr().err and rel.state()[rp.FIELD] == record


def test_a_recorded_run_must_be_readable_and_the_one_that_failed(rel, capsys):
    record = {"run": RUN, "attempt": 1, "tag_object": OBJ, "commit": COMMIT}
    rel.remember(**{rp.FIELD: record})
    rel.world.broken = f"actions/runs/{RUN}"
    assert again(rel) == 1 and "is unreadable" in capsys.readouterr().err
    rel.world.broken = None
    rel.world.others.append(rel.world.run | {"id": 98})
    rel.world.run["conclusion"] = "startup_failure"
    assert again(rel) == 1 and "is not the recorded run" in capsys.readouterr().err


def test_only_an_unfinished_release_candidate_with_a_reason(rel, capsys):
    for argv in (["1.2.4", "--republish", "--reason", REASON], [V, "--republish"], [V, "--republish", "--reason", REASON, "--intro", "x"]):
        with pytest.raises(SystemExit):
            rel.main(argv)
    assert "--republish needs an exact release candidate" in capsys.readouterr().err
    assert rel.main([V, "--republish", "--reason", "short"]) == 1
    rel.remember(finished=True)
    assert again(rel) == 1 and "not the unfinished" in capsys.readouterr().err
    assert rel.world.posts == []



RERUN = f"gh run rerun {RUN} --failed"
FINAL = "v1.2.4"


@pytest.mark.parametrize("tag, change, said, never", [
    (TAG, lambda w: None, "sm release resume 1.2.4rc3 --republish", "--replace-tag"),
    (TAG, lambda w: w.run.update(conclusion="cancelled"), "--republish", RERUN),
    (TAG, lambda w: w.others.append(w.run | {"id": 98}), RERUN, "--republish"),
    (TAG, lambda w: w.run.update(run_attempt=3), "--absorb", "--republish"),
    (FINAL, lambda w: None, "sm release resume 1.2.4 --replace-tag", "--republish"),
    (FINAL, lambda w: w.run.update(conclusion="cancelled"), RERUN, "--replace-tag"),
    (FINAL, lambda w: w.run.update(conclusion="timed_out"), RERUN, "--replace-tag"),
    (FINAL, lambda w: w.run.update(run_attempt=2), RERUN, "--replace-tag"),
    (FINAL, lambda w: w.others.append(w.run | {"id": 98}), RERUN, "--replace-tag"),
    (FINAL, lambda w: w.jobs.update({1: [("Tag the release", "failure")]}), RERUN, "--replace-tag"),
    (FINAL, lambda w: setattr(w, "broken", "attempts/1/jobs"), RERUN, "--replace-tag"),
    (FINAL, lambda w: w.run.update(run_attempt=3), "sm release resume patch", "--replace-tag"),
    (FINAL, lambda w: w.releases.append({"id": 7, "tag_name": FINAL, "draft": True}), "releases/7; when main needs", "--republish"),
    (FINAL, lambda w: w.releases.append({"id": 7, "tag_name": FINAL, "draft": True, "published_at": "2026-12-22T07:21:58Z"}), "so delete nothing of it", "-X DELETE"),
])
def test_the_drive_stops_at_a_failed_publish_and_names_a_step_that_works(rel, monkeypatch, tag, change, said, never):
    monkeypatch.setattr(rel, "tag_commit", lambda name: COMMIT)
    monkeypatch.setattr(rel, "release_published", lambda name: False)
    change(rel.world)
    with pytest.raises(rel.Stop) as stop:
        rel.publish_watch(tag)()
    assert said in str(stop.value) and never not in str(stop.value)
    assert rel.seen == ["signing"]


@pytest.mark.parametrize("change", [
    lambda w: w.run.update(status="in_progress", conclusion=None),
    lambda w: w.run.update(conclusion="success"),
    lambda w: w.others.append(w.run | {"id": 98, "conclusion": "success"}),  # published beside the failed run, not readable yet
    lambda w: w.releases.append({"id": 7, "tag_name": TAG, "draft": False}),  # published, a later job failed
    lambda w: setattr(w, "broken", "release-tag.yml/runs"),
    lambda w: w.others.append(w.run | {"id": 98, "status": "queued", "conclusion": None}),
])
def test_the_drive_keeps_waiting_while_the_release_may_still_come(rel, monkeypatch, change):
    asked = []
    monkeypatch.setattr(rel, "tag_commit", lambda name: asked.append(name) or COMMIT)
    change(rel.world)
    check = rel.publish_watch(TAG)
    check()
    check()
    assert asked == [TAG] and rel.seen == ["signing", "signing"], "the runs are read at most every 20 seconds"
    monkeypatch.setattr(rel, "tag_commit", lambda name: "")
    rel.publish_watch(TAG)()
