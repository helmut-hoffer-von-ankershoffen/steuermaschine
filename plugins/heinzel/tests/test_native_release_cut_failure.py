"""Why a run of Core's cut workflow failed (`release_lib/cut_failure.py`), what the follower, the queue log and the build timer make
of it, and that no ALERT asks for a fix on main when GitHub was the cause. The first two logs are the two cuts that failed so far."""

import pytest
from test_native_queue_release_watch import answer, world  # noqa: F401 - the watch's fixture
from test_native_queue_release_watch import run as listed
from test_native_rc_timer import NOW, lane, run
from test_native_release_rc import SHA
from test_native_release_rc_branch import (  # noqa: F401 - the follower's fixtures
    PUBLIC,
    RED,
    VERSION,
    branch,
    facts,
    followed,
    gh,
    on_github,
    request,
    rt,
    stored,
)

from steuermaschine.github import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine.native import using
from steuermaschine.protocols import Busy
from steuermaschine_heinzel.native import rc_follow, rc_timer
from steuermaschine_heinzel.native.queue_lib import cut_off, release_watch
from steuermaschine_heinzel.native.release_lib import cut_failure, rc
from steuermaschine_heinzel.native.release_lib.candidate_capacity import NOT_ACQUIRED

JOB, STEP = "Plan, stamp and verify the candidate", "Choose the tested base and the next candidate"
READ = "Command ['/usr/bin/gh', 'api', 'repos/o/r/commits/ebbcc59ec/pulls'] returned non-zero exit status 1."
RC42 = f"tool error: CalledProcessError: {READ}"  # run 51354240000, 23 Dec 2026
WAITED = "wait: the macos run covering 47d5b6c96 failed its first attempt; waiting for its retry"  # run 51064779904, 22 Dec 2026


def log(*lines, code=70, job=JOB, step=STEP):
    said = ["\ufeff##[group]Run git fetch --quiet --force --tags origin", "##[endgroup]", "warning: `--frozen` has no effect when used alongside `--no-project`",
            *lines, f"##[error]Process completed with exit code {code}."]
    return "".join(f"{job}\t{step}\t2026-12-23T14:19:53.6681899Z {line}\n" for line in said)


def jobs(*names, step=STEP):
    steps = [{"name": "Hold gate", "conclusion": "success"}, *([{"name": step, "conclusion": "failure"}] if step else [])]
    return {"jobs": [{"id": 7 + n, "name": name, "conclusion": "failure", "steps": steps if step else []} for n, name in enumerate(names or (JOB,))]
            + [{"id": 99, "name": "Push the release branch and the tag", "conclusion": "skipped", "steps": []}]}


def ended(hub, text, **more):
    hub.on("actions/runs/1/jobs", more.get("jobs", jobs()))
    hub.on("run view 1", text)
    hub.on("/annotations", more.get("annotations", []))
    return cut_failure.read(Gh(hub, repo="o/r"), "o/r", 1)


# ----------------------------------------------------------------------------- the cause
@pytest.mark.parametrize("line", [
    RC42,
    f"tool error: CommandFailedError: {READ} It said: gh: Server Error (HTTP 502)",
    f"tool error: CommandFailedError: {READ} It said nothing.",
    f"tool error: CommandFailedError: {READ} It said: gh: API rate limit exceeded for installation ID 1. (HTTP 403)",
    'tool error: CommandFailedError: x It said: Get "https://api.github.com/repos/o/r": net/http: TLS handshake timeout',
    "tool error: TimeoutExpired: Command ['/usr/bin/gh', 'api', 'x'] timed out after 30 seconds",
    "fatal: unable to access 'https://github.com/o/r/': The requested URL returned error: 503",
    "fatal: unable to access 'https://github.com/o/r/': Could not resolve host: github.com",
    "Unable to download artifact(s): connect ECONNRESET 140.82.121.3:443",
])
def test_a_github_that_did_not_answer_is_the_cause(line):
    found = ended(FakeGh(), log(line))
    assert found == (f"{STEP}: {line}"[:len(STEP) + 2 + cut_failure.LONGEST], True)


@pytest.mark.parametrize("line", [
    WAITED,
    "refused: main is red at 47d5b6c96: the push run covering it failed its retry; fix main first",
    "refused: git fetch failed: connection reset",  # Core's script decided: its refusal counts, whatever it quotes
    f"tool error: CommandFailedError: {READ} It said: gh: Not Found (HTTP 404)",
    f"tool error: CommandFailedError: {READ} It said: gh: Resource not accessible by integration (HTTP 403)",
    f"tool error: CommandFailedError: {READ} It said: gh: No commit found for SHA: abc (HTTP 422)",
    f"tool error: CommandFailedError: {READ} It said: words that nobody knows",
    "tool error: KeyError: 'sha'",
    "tool error: CalledProcessError: Command ['/usr/bin/git', 'rev-parse', 'x'] returned non-zero exit status 1.",
    "Traceback (most recent call last):",
])
def test_everything_else_is_not_githubs_fault_and_is_told_all_the_same(line):
    assert ended(FakeGh(), log(line, code=1)) == (f"{STEP}: {line}", False)


def test_a_test_that_failed_beside_a_broken_connection_stays_a_failed_test():
    found = ended(FakeGh(), log("============ test session starts ============", "FAILED tests/x_test.py::test_a - 1 failed", "connection reset by peer"))
    assert not found.github


def test_an_action_says_why_in_its_error_and_the_last_message_counts():
    text = f"{JOB}\tCheckout\t2026-12-23T14:19:53Z ##[error]fatal: unable to access 'https://github.com/o/r/': The requested URL returned error: 500\n" \
           f"{JOB}\tCheckout\t2026-12-23T14:19:54Z ##[error]The process '/usr/bin/git' failed with exit code 128\n" \
           f"{JOB}\tCheckout\t2026-12-23T14:19:55Z Cleaning up orphan processes\n"
    assert ended(FakeGh(), text, jobs=jobs(step="Checkout")) == (
        "Checkout: fatal: unable to access 'https://github.com/o/r/': The requested URL returned error: 500", True)
    assert ended(FakeGh(), log("error: an early one", RC42, "", "last line")).why == f"{STEP}: {RC42}"
    assert ended(FakeGh(), log(f"\x1b[31m{RC42}\x1b[0m", "last line")).why == f"{STEP}: {RC42}"
    assert ended(FakeGh(), log("only words")).why == f"{STEP}: only words"


AGAIN = [f"GitHub gave no usable answer, asked again in {pause} s. It said: words that nobody knows" for pause in (5, 20, 60)]


def test_a_read_that_core_repeated_to_the_end_is_githubs_unless_the_last_answer_was_a_clear_no():
    last = f"tool error: CommandFailedError: {READ} It said: "
    assert ended(FakeGh(), log(*AGAIN, last + "words that nobody knows")) == (f"{STEP}: {last}words that nobody knows", True)
    assert ended(FakeGh(), log(*AGAIN, last + "gh: Not Found (HTTP 404)")) == (f"{STEP}: {last}gh: Not Found (HTTP 404)", False)


@pytest.mark.parametrize("line", [
    "Not ready: environment release does not admit branch main only",
    "error: v0.9.99rc42 or release/v0.9.99rc42 already exists on origin; the next request takes the next number",
    "tool error: KeyError: 'sha'",
    "TypeError: 'NoneType' object is not subscriptable",
    "tool error: CalledProcessError: Command '['/usr/bin/git', 'rev-parse', 'x']' returned non-zero exit status 128.",
    "tool error: CommandFailedError: Command '['/usr/bin/git', '-C', 'x', 'show', 'fetch']' returned non-zero exit status 128. It said: fatal: x",
    "tool error: TimeoutExpired: Command '['uv', 'pip', 'install']' timed out after 300 seconds",
    "/tmp/x.sh: line 9: unexpected EOF while looking for matching `\"'",
    "jq: error (at <stdin>:0): Unfinished JSON term at EOF",
])
def test_a_hiccup_that_was_over_does_not_make_our_own_failure_githubs(line):
    shell = line.startswith(("/tmp", "jq"))  # these stand behind the `gh` that ended their pipe
    for before in ([], AGAIN[:1], [] if shell else ["gh: Server Error (HTTP 502)"]):
        assert ended(FakeGh(), log(*before, line, code=1)) == (f"{STEP}: {line}", False)


def test_a_read_and_a_fetch_that_never_got_an_answer_are_githubs_as_python_writes_them():
    for command in ("['/usr/bin/gh', 'api', 'repos/o/r/pulls']", "['/usr/bin/git', '-C', '/w/x', 'fetch', '--quiet', 'origin']", "['git', 'fetch', 'origin']"):
        for end in ("returned non-zero exit status 1. It said: new words", "timed out after 30 seconds"):
            assert ended(FakeGh(), log(*AGAIN, f"tool error: CommandFailedError: Command '{command}' {end}")).github
    assert ended(FakeGh(), log("tool error: x: Command '['/usr/bin/gh', 'api', 'x']' returned non-zero exit status 1. It said: Get \"https://x\": EOF")).github


UNREADABLE = "Not ready: the rulesets cannot be read (CommandFailedError: gh: Server Error (HTTP 502))"


@pytest.mark.parametrize(("lines", "github"), [
    ([UNREADABLE], True), ([UNREADABLE, UNREADABLE], True),
    (["Not ready: environment release does not admit branch main only", UNREADABLE], False),
    (["Not ready: environment release does not admit branch main only", *["more"] * 9, UNREADABLE], False)])
def test_every_setting_that_is_not_ready_has_to_be_githubs(lines, github):
    assert ended(FakeGh(), log(*lines, code=1)) == (f"{STEP}: {UNREADABLE}", github)


def test_every_failed_job_has_to_be_githubs():
    both = log(RC42) + log("refused: no", job="Push")
    assert ended(FakeGh(), both, jobs=jobs(JOB, "Push")) == (f"{STEP}: {RC42}; {STEP}: refused: no", False)
    assert ended(FakeGh(), both, jobs=jobs("Push", JOB)) == (f"{STEP}: refused: no; {STEP}: {RC42}", False)
    assert ended(FakeGh(), log(RC42) + log(RC42, job="Push"), jobs=jobs(JOB, "Push")).github


@pytest.mark.parametrize(("messages", "github"), [
    ([NOT_ACQUIRED], True), ([cut_off.GITHUB_FAULTS[1]], True), ([NOT_ACQUIRED, "Unrecognized function: 'x'"], False), (["Unrecognized function: 'x'"], False), ([], False)])
def test_a_job_that_never_ran_a_step_is_githubs_only_when_github_says_so(messages, github):
    rows = [{"annotation_level": "failure", "message": message} for message in messages] + [{"annotation_level": "warning", "message": "old Node"}]
    found = ended(FakeGh(), "", jobs=jobs(step=""), annotations=rows)
    assert found == (f"{JOB}: {messages[0] if github else 'it failed without a failed step'}", github)


def test_what_cannot_be_read_is_no_cause():
    assert ended(FakeGh(), "") is None  # the log is not there yet
    assert ended(FakeGh(), log(RC42), jobs=500) is None
    assert ended(FakeGh(), log(RC42), jobs={"jobs": ["x"]}) is None
    assert ended(FakeGh(), "", jobs=jobs(step=""), annotations=500) is None
    assert ended(FakeGh(), "", jobs={"jobs": []}) == ("", False)  # cancelled: no job failed


# ----------------------------------------------------------------------------- the follower
def follow(rt, gh, monkeypatch, line, steps=None, tags="refs/tags/v0.9.99rc16\n", **request_):  # noqa: F811
    request(rt, **request_)
    gh.on("git/matching-refs/tags/v", tags)
    gh.on("actions/runs/1/jobs", jobs())
    with using(rt):
        on_github(gh, monkeypatch, steps or [{"cut": RED, "log": log(line)}])
        return followed(rt)


def test_a_cut_that_github_ended_is_asked_for_once_more_without_an_alert(branch, rt, gh, monkeypatch):  # noqa: F811
    done, code = follow(rt, gh, monkeypatch, RC42)
    row = stored(rt)
    assert code == 1 and done.state == rc.FAILED and rt.alarms == {}
    assert row["again"] is True and row["github"] == 1 and row["told"] is False
    assert row["why"] == f"Core's cut run 1 ended failure ({STEP}: {RC42}); GitHub was the cause, the build timer asks for it once more"
    store = rt.providers.store
    assert rc_timer.branch_failed(store) == "" and rc_timer.cutting(store) == ""
    monkeypatch.setattr(rc_timer, "local_state", lambda _store: ("", "", ""))
    assert rc_timer.decide("live", facts(gh, store, [run(3, SHA), lane(4, SHA)]))[0] == "would-cut"


def again_after(rt, before):  # noqa: F811
    """The next request of the same version, after the one that BEFORE describes."""
    store = rt.providers.store
    older = {**stored(rt), "at": "2020-01-01T00:00:00Z", **before}
    request(rt)
    data = store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)
    data["requests"].insert(1, older)
    store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, data)


@pytest.mark.parametrize(("before", "once_more"), [
    ({}, False), ({"state": rc.PUBLISHED, "github": 0, "again": False}, True), ({"github": 0, "again": False}, True)],
    ids=["github-again", "published", "another-cause"])
def test_the_second_cut_in_a_row_that_github_ends_alerts_and_waits(branch, rt, gh, monkeypatch, before, once_more):  # noqa: F811
    follow(rt, gh, monkeypatch, RC42)
    again_after(rt, before)
    with using(rt):
        on_github(gh, monkeypatch, [{"cut": RED, "log": log(RC42)}])
        followed(rt)
    assert stored(rt)["again"] is once_more and (rc_follow.ALARM not in rt.alarms) is once_more
    assert (rc_timer.branch_failed(rt.providers.store) == "") is once_more


def test_another_cause_alerts_with_its_words_and_waits_for_a_person(branch, rt, gh, monkeypatch):  # noqa: F811
    follow(rt, gh, monkeypatch, WAITED)
    assert WAITED in rt.alarms[rc_follow.ALARM] and stored(rt)["again"] is False and stored(rt)["github"] == 0
    assert WAITED in rc_timer.branch_failed(rt.providers.store)


@pytest.mark.parametrize(("name", "value"), [("SM_HEINZEL__RC_TIMER", "shadow"), ("SM_HEINZEL__RC_PATH", "main")])
def test_without_a_live_timer_on_this_path_nobody_asks_again_so_it_alerts(branch, tmp_path, gh, monkeypatch, name, value, request):  # noqa: F811
    monkeypatch.setenv(name, value)
    world_ = request.getfixturevalue("rt")
    follow(world_, gh, monkeypatch, RC42)
    assert RC42 in world_.alarms[rc_follow.ALARM] and stored(world_)["again"] is False and stored(world_)["github"] == 1


def test_the_words_are_waited_for_and_a_log_that_never_comes_is_said(branch, rt, gh, monkeypatch):  # noqa: F811
    follow(rt, gh, monkeypatch, RC42, [{"cut": RED, "log": ""}, {"cut": RED, "log": ""}, {"cut": RED, "log": log(RC42)}])
    assert RC42 in stored(rt)["why"] and rt.alarms == {}
    follow(rt, gh, monkeypatch, RC42, [{"cut": RED, "log": ""}])
    assert "(its log cannot be read)" in rt.alarms[rc_follow.ALARM] and stored(rt)["again"] is False


@pytest.mark.parametrize("tag", [f"v{VERSION}", "v0.9.99rc18"])
def test_a_push_that_arrived_though_its_answer_was_lost_is_followed_and_not_asked_for_again(branch, rt, gh, monkeypatch, tag):  # noqa: F811
    """Also under a later number that Core gave it. The first look saw no tag yet."""
    follow(rt, gh, monkeypatch, "fatal: the remote end hung up unexpectedly", tags=f"refs/tags/{tag}\n",
           steps=[{"cut": RED, "log": log("fatal: the remote end hung up unexpectedly")}, {"tag": tag, "tagged": True, "release": PUBLIC}])
    row = stored(rt)
    assert (row["version"], row["state"], row["tagged"]) == (tag.removeprefix("v"), rc.PUBLISHED, True) and not row["again"] and rt.alarms == {}


def test_tags_that_cannot_be_read_are_no_missing_tag(branch, rt, gh, monkeypatch):  # noqa: F811
    looks = []
    slept = rt.providers.clock.sleep
    monkeypatch.setattr(rt.providers.clock, "sleep", lambda seconds: (looks.append(seconds), slept(seconds)))
    done, code = follow(rt, gh, monkeypatch, RC42, tags=502)
    row = stored(rt)
    assert (code, done.state, row["again"], row["github"]) == (1, rc.FAILED, False, 0)
    assert f"whether v{VERSION} was pushed cannot be read" in rt.alarms[rc_follow.ALARM] and RC42 in rt.alarms[rc_follow.ALARM]
    assert len([s for s in looks if s == rc_follow.POLL_SECONDS]) == rc_follow.UNREAD
    assert rc_timer.branch_failed(rt.providers.store)


def test_tags_that_can_be_read_a_little_later_decide(branch, rt, gh, monkeypatch):  # noqa: F811
    slept = rt.providers.clock.sleep
    monkeypatch.setattr(rt.providers.clock, "sleep", lambda seconds: (gh.on("git/matching-refs/tags/v", ""), slept(seconds)))
    follow(rt, gh, monkeypatch, RC42, tags=502)
    assert stored(rt)["again"] is True and rt.alarms == {}


# ----------------------------------------------------------------------------- the queue log
def told(rt, now=NOW):  # noqa: F811
    lines, notes = [], []
    rc_timer.tell(rt.providers.store, now, lines.append, notes.append)
    return lines, notes


def test_the_queue_log_says_once_what_failed(branch, rt, gh, monkeypatch, tmp_path):  # noqa: F811
    assert told(rt) == ([], [])
    follow(rt, gh, monkeypatch, RC42)
    now = stored(rt)["ended"]
    lines, notes = told(rt, now)
    assert lines == notes == [f"rc timer: the cut of {VERSION} FAILED: {stored(rt)['why']}"] and RC42 in lines[0]
    assert told(rt, now) == ([], []) and rt.alarms == {}


@pytest.mark.parametrize(("state", "why", "said"), [(rc.PUBLISHED, "", f"{VERSION} is published"), (rc.NOTHING, "no news", f"{VERSION} was not cut: no news")])
def test_a_good_end_is_logged_but_no_note(rt, state, why, said):  # noqa: F811
    request(rt, state, ended=5.0, why=why, told=False)
    assert told(rt) == ([f"rc timer: {said}"], [])
    request(rt, state, ended=5.0, why=why)  # an end of before this sm: nobody asks for it now
    assert told(rt) == ([], [])


def test_the_end_of_a_build_that_is_published_again_is_told_again(rt):  # noqa: F811
    request(rt, rc.PUBLISHED, ended=5.0, told=True)
    assert told(rt) == ([], [])
    with using(rt):
        rc_follow.mark(rt.providers.store, VERSION, ended=6.0, told=False)
    assert told(rt)[0] == [f"rc timer: {VERSION} is published"]


def test_a_cut_that_is_not_asked_for_again_in_an_hour_alerts_until_it_is(rt, tmp_path):  # noqa: F811
    request(rt, rc.FAILED, ended=1000.0, why="boom", github=1, again=True, told=True)
    (tmp_path / rc_timer.STATE_FILE).write_text('{"line": "skipped: main is red"}')
    told(rt, 1000.0 + rc_timer.ASK_SECONDS)
    assert rt.alarms == {}
    told(rt, 1001.0 + rc_timer.ASK_SECONDS)
    text = rt.alarms[rc_timer.NOT_ASKED_ALARM]
    assert "boom, but not within 60 min (its last slot: skipped: main is red)" in text and VERSION in text
    again_after(rt, {})
    told(rt, 1001.0 + rc_timer.ASK_SECONDS)
    assert rt.alarms == {}


def test_the_drive_that_only_asks_for_the_cut_is_not_called_a_success(rt, tmp_path, monkeypatch):  # noqa: F811
    from steuermaschine_heinzel.native.queue_lib import overrides

    monkeypatch.setattr(overrides, "auto_audit", lambda action, **fields: None)
    lines = []
    assert rc_timer.take_lock({"pid": 4242, "version": VERSION, "sha": SHA, "at": int(NOW), "path": "branch"})
    (tmp_path / rc_timer.DRIVE_EXIT).write_text("0\n")
    rc_timer.settle(rt.providers.store, NOW, lines.append, lambda line: None)
    assert lines == [f"rc timer (live): Core was asked for the cut of {VERSION} (pid 4242); how it ends follows here"]


def test_the_tick_tells_the_end_and_a_held_record_waits_for_the_next_tick(branch, rt, gh, monkeypatch):  # noqa: F811
    monkeypatch.setattr(rc_timer, "evaluate", lambda *a: rc_timer.Decision(mode="live", action="skipped", reason="x", at="", slot="", hours=""))
    monkeypatch.setattr(rc_follow, "unasked_tags", lambda rt: [])
    request(rt, rc.FAILED, ended=5.0, why="boom", told=False)
    lines = []
    real = rc_timer.tell
    monkeypatch.setattr(rc_timer, "tell", lambda *a: (_ for _ in ()).throw(Busy("held")))
    with using(rt):
        rc_timer.slot(rt, NOW, {}, "ci.yml", lines.append, lambda line: None)
        assert "the next tick looks again" in lines[0] and "boom" not in " ".join(lines)
        monkeypatch.setattr(rc_timer, "tell", real)
        rc_timer.slot(rt, NOW, {}, "ci.yml", lines.append, lambda line: None)
    assert f"rc timer: the cut of {VERSION} FAILED: boom" in lines


# ----------------------------------------------------------------------------- the watch of main's release workflows
AT = "2026-12-21T11:59:00Z"  # `listed` runs were created at 12:00


@pytest.mark.parametrize(("row", "alarm"), [
    ({"state": rc.FAILED, "github": 8, "again": True}, False),
    ({"state": rc.FAILED, "github": 8, "again": False}, False),  # the second in a row: the follower's own ALERT says so
    ({"state": rc.CUTTING}, False),  # its follower reads the cause just now
    ({"state": rc.CUTTING, "at": "2026-12-21T12:00:01Z"}, True),  # a request after that run
    ({"state": rc.FAILED, "github": 0}, True),
    ({"state": rc.FAILED, "github": 7}, True),
    ({"state": rc.TAGGED}, True),
])
def test_a_cut_that_github_ended_asks_for_no_fix_on_main(world, monkeypatch, row, alarm):  # noqa: F811
    monkeypatch.setattr(release_watch, "requests", lambda: {"requests": [{"version": VERSION, "at": AT, **row}]})
    world.answers.append((0, answer([listed(8, "candidate.yml", "failure"), listed(5, "candidate.yml", "success")])))
    assert list(world.tick()) == (["release-workflow:candidate.yml"] if alarm else [])


def test_only_failed_cuts_are_passed_over_and_an_unreadable_record_hides_nothing(world, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(release_watch, "requests", lambda: asked.append(1) or {"requests": [{"version": VERSION, "at": AT, "state": rc.CUTTING}]})
    world.answers.append((0, answer([listed(8, "publish.yml", "failure"), listed(9, "candidate.yml", "success")])))
    assert list(world.tick()) == ["release-workflow:publish.yml"] and asked == []
    monkeypatch.setattr(release_watch, "requests", lambda: (_ for _ in ()).throw(OSError("disk")))
    world.answers.append((0, answer([listed(10, "candidate.yml", "failure")])))
    assert "release-workflow:candidate.yml" in world.tick() and any("every failed cut counts" in line for line in world.logs)


def test_the_watch_reads_the_requests_of_this_store(rt):  # noqa: F811
    request(rt, rc.FAILED, github=8)
    with using(rt):
        assert rc.ended_by_github(release_watch.requests(), 8)
