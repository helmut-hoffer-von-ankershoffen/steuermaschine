"""queue_lib.merge_author: what GitHub merges for sm carries the owner's noreply address, or is not merged."""

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native.queue_lib import auto_arm, hzlib, merge_author

HEAD = "a" * 40


class Gh:
    def __init__(self, node=(0, "node\n"), answer=(0, "{}")):
        self.node, self.answer, self.calls = node, answer, []

    def __call__(self, *args):
        self.calls.append(args)
        return self.answer if args[:2] == ("api", "graphql") else self.node


def variables(call):
    return dict(word.split("=", 1) for word in call[5::2])


def test_the_owners_address_is_a_noreply_one():
    assert merge_author.read("o/r") == (hzlib.OWNER_EMAIL, "")


def test_a_merge_now_is_pinned_squashed_and_has_the_author():
    gh = Gh()
    assert merge_author.merge_now(gh, "o/r", "7", HEAD, "chore(release): v1") == (0, "{}")
    assert gh.calls[0] == ("pr", "view", "7", "-R", "o/r", "--json", "id", "--jq", ".id")
    assert "expectedHeadOid: $head, mergeMethod: SQUASH, authorEmail: $email" in gh.calls[1][3]
    assert variables(gh.calls[1]) == {"pr": "node", "head": HEAD, "email": hzlib.OWNER_EMAIL, "subject": "chore(release): v1"}
    merge_author.merge_now(gh, "o/r", "7", HEAD)
    assert "subject" not in variables(gh.calls[3])  # GitHub's default title, as before


@pytest.mark.parametrize(("answer", "commit"), [
    ((0, json.dumps({"data": {"mergeBranch": {"mergeCommit": {"oid": HEAD}}}})), HEAD),
    ((0, json.dumps({"data": {"mergeBranch": {"mergeCommit": None}}})), ""),
    ((0, "no json"), ""),
    ((0, json.dumps({"data": {"mergeBranch": {"mergeCommit": {"oid": 5}}}})), ""),
    ((1, json.dumps({"data": {"mergeBranch": {"mergeCommit": {"oid": HEAD}}}})), ""),
])
def test_a_branch_merge_returns_its_commit_or_none(answer, commit):
    gh = Gh(answer=answer)
    assert merge_author.merge_branch(gh, "o/r", "fix/x", "main", "m") == (*answer, commit)
    assert variables(gh.calls[1]) == {"repository": "node", "base": "fix/x", "head": "main", "message": "m", "email": hzlib.OWNER_EMAIL}


@pytest.mark.parametrize("node", [(1, "HTTP 502"), (0, " \n")])
def test_an_unread_id_merges_nothing(node):
    gh = Gh(node=node)
    assert merge_author.merge_now(gh, "o/r", "7", HEAD) == (1, "the id of PR 7 cannot be read; nothing was merged")
    assert merge_author.merge_branch(gh, "o/r", "fix/x", "main", "m") == (1, "the id of o/r cannot be read; nothing was merged", "")
    assert not [call for call in gh.calls if call[:2] == ("api", "graphql")]


@pytest.mark.parametrize("address", ["", "someone@example.com"])
def test_without_a_noreply_address_github_is_not_even_asked(monkeypatch, address):
    monkeypatch.setattr(hzlib, "OWNER_EMAIL", address)
    gh = Gh()
    code, why = merge_author.merge_now(gh, "o/r", "7", HEAD)
    assert merge_author.merge_branch(gh, "o/r", "fix/x", "main", "m") == (1, why, "")
    assert code == 1 and why.startswith("OWNER_EMAIL of queue_lib/hzlib.py is n") and "example.com" not in why and not gh.calls


def refused(message, field="mergePullRequest"):
    """The answer as `gh api graphql` prints it: the message comes last."""
    where = [{"line": 2, "column": 3}]
    return 1, json.dumps({"data": {field: None}, "errors": [{"type": "UNPROCESSABLE", "path": [field], "locations": where, "message": message}]})


@pytest.mark.parametrize(("out", "words"), [
    (refused("Base branch was modified")[1], "Base branch was modified"),
    (json.dumps({"errors": [{"message": "one"}, {"message": "two"}]}), "one; two"),
    (json.dumps({"message": "Head branch was modified", "status": "409"}), "Head branch was modified"),
    ("X Pull request is not mergeable\nGraphQL: Pull request is in clean status\n\n", "GraphQL: Pull request is in clean status"),
    (json.dumps(["x"]), '["x"]'), ("", ""), ("no user someone@example.com", "no user [address]"),
])
def test_a_refusal_is_githubs_own_words(out, words):
    assert merge_author.refusal("o/r", out) == words


def test_every_call_returns_the_words_and_names_the_setting_for_a_refused_address():
    gh = Gh(answer=refused("Invalid email address"))
    code, why = merge_author.merge_now(gh, "o/r", "7", HEAD)
    assert code == 1 and why.startswith("Invalid email address: ") and merge_author.SETTING in why
    assert merge_author.merge_branch(gh, "o/r", "fix/x", "main", "m") == (1, why, "")


# ----------------------------------------------------------------------------- GitHub is asked before the first merge
@pytest.fixture
def github(real_author, monkeypatch):
    """GitHub's answers in turn (the last repeats), the questions asked, the alarms and the clock."""
    world = SimpleNamespace(answers=["true"], asked=[], alarms=[], now=1_800_000_000.0, code=0)

    def gh(*args):
        world.asked.append(args)
        return world.code, (world.answers.pop(0) if len(world.answers) > 1 else world.answers[0]) + "\n"

    monkeypatch.setattr(hzlib, "gh", gh)
    monkeypatch.setattr(merge_author.time, "time", lambda: world.now)
    monkeypatch.setattr(merge_author.wire, "raise_alarm", lambda *said: world.alarms.append(said))
    monkeypatch.setattr(merge_author.wire, "clear_alarm", lambda key: world.alarms.append(("clear", key)))
    return world


def test_the_question_brings_back_no_address(github):
    assert merge_author.read("o/r") == (hzlib.OWNER_EMAIL, "")
    [ask] = github.asked
    assert ask[:2] == ("api", "graphql") and "viewerPossibleCommitEmails" in ask[3] and ask[4:8] == ("-f", "owner=o", "-f", "name=r")
    assert ask[8] == "--jq" and f'any(ascii_downcase == "{hzlib.OWNER_EMAIL.lower()}")' in ask[9]  # `gh` itself makes true or false of the list


@pytest.mark.skipif(not shutil.which("jq"), reason="jq is not installed")
@pytest.mark.parametrize(("listed", "answer"), [
    ([hzlib.OWNER_EMAIL], "true"), (["someone@example.com", hzlib.OWNER_EMAIL.upper()], "true"), (["someone@example.com"], "false"), ([], "unknown"), (None, "unknown")])
def test_the_question_reads_the_list(github, listed, answer):
    """An empty list is no answer: it must not stop every merge."""
    merge_author.asks("o/r", hzlib.OWNER_EMAIL)
    data = json.dumps({"data": {"repository": {"viewerPossibleCommitEmails": listed}}})
    assert subprocess.run(["jq", "-r", github.asked[0][9]], input=data, capture_output=True, text=True, check=True).stdout.strip() == answer


def test_a_yes_is_kept_for_a_day_and_for_this_address_alone(github, monkeypatch):
    for hours in (0, 1, 23):
        github.now += hours and 3600 * (hours - (1 if hours == 23 else 0))
        merge_author.begin()  # another tick
        assert merge_author.read("o/r")[1] == ""
    assert len(github.asked) == 1 and github.alarms == [("clear", "merge-author")]
    kept = (statedir.root() / merge_author.KEPT).read_text()
    assert "@" not in kept and json.loads(kept)["o/r"]["until"] == 1_800_000_000.0 + 86400
    merge_author.read("o/other")
    assert len(github.asked) == 2
    github.now += 7200
    merge_author.begin()
    merge_author.read("o/r")
    assert len(github.asked) == 3  # the day is over
    monkeypatch.setattr(hzlib, "OWNER_EMAIL", "2+other@users.noreply.github.com")
    merge_author.begin()
    merge_author.read("o/r")
    assert len(github.asked) == 4


@pytest.mark.parametrize("kept", ["no json", "[]", '{"o/r": 5}', '{"o/r": {"of": 1, "until": "x"}}', '{"o/r": {"until": 9e99}}'])
def test_a_damaged_note_is_no_yes(github, kept):
    (statedir.root() / merge_author.KEPT).write_text(kept)
    github.answers = ["false"]
    assert merge_author.read("o/r") == ("", merge_author.CLOSED)


def test_a_no_merges_nothing_raises_one_alert_and_is_asked_again_each_tick(github):
    github.answers = ["false", "false", "true"]
    gh = Gh()
    for _ in range(5):
        assert merge_author.merge_now(gh, "o/r", "7", HEAD) == (1, merge_author.CLOSED)
    assert merge_author.merge_branch(gh, "o/r", "fix/x", "main", "m") == (1, merge_author.CLOSED, "")
    assert not gh.calls and len(github.asked) == 1 and not (statedir.root() / merge_author.KEPT).exists()
    [(key, level, text)] = github.alarms
    assert (key, level) == ("merge-author", "ALERT") and "Keep my email addresses private" in text and "@" not in text
    merge_author.begin()
    assert merge_author.read("o/r")[1] == merge_author.CLOSED and len(github.asked) == 2
    merge_author.begin()
    assert merge_author.read("o/r")[1] == "" and github.alarms[-1] == ("clear", "merge-author")  # switched on: it goes on by itself


@pytest.mark.parametrize(("code", "answer"), [(1, '{"data": {"repository": {"viewerPossibleCommitEmails": ["someone@example.com"]}}}'), (0, "unknown"), (75, "")])
def test_an_answer_that_cannot_be_read_holds_nothing_back_and_is_not_kept(github, capsys, code, answer):
    github.code, github.answers = code, [answer]
    assert merge_author.read("o/r") == (hzlib.OWNER_EMAIL, "") and not github.alarms
    assert not (statedir.root() / merge_author.KEPT).exists() and "example.com" not in "".join(capsys.readouterr())


def test_a_kept_yes_ends_when_github_refuses_the_address_after_all(github):
    merge_author.read("o/r")
    merge_author.read("o/other")
    merge_author.merge_now(Gh(answer=refused("Invalid email address")), "o/r", "7", HEAD)
    kept = json.loads((statedir.root() / merge_author.KEPT).read_text())
    assert "until" in kept["o/other"] and "until" not in kept["o/r"]
    github.answers = ["false"]
    assert merge_author.read("o/r")[1] == merge_author.CLOSED


ALERTS = pytest.mark.parametrize(("code", "answer"), [(0, "true"), (0, "unknown"), (1, ""), (75, "")], ids=["yes", "unknown", "error", "limit"])


def merges(repo="o/r", message="Invalid email address someone@example.com"):
    return {"now": lambda: merge_author.merge_now(Gh(answer=refused(message)), repo, "7", HEAD)[1],
            "branch": lambda: merge_author.merge_branch(Gh(answer=refused(message, "mergeBranch")), repo, "fix/x", "main", "m")[1],
            "said": lambda: merge_author.refusal(repo, f"GraphQL: {message} (enablePullRequestAutoMerge)")}


@ALERTS
@pytest.mark.parametrize("way", ["now", "branch", "said"])
def test_the_first_refusal_is_the_alert_when_the_question_was_unreadable_or_said_yes(github, code, answer, way):
    """Every PR waits for the account, and its own alarm is silent for that reason: this one must come in the same tick."""
    github.code, github.answers = code, [answer]
    words = merges()[way]()
    (key, level, text), *rest = [said for said in github.alarms if said[0] != "clear"]
    assert (key, level, rest) == ("merge-author", "ALERT", [])
    assert "Invalid email address" in text and merge_author.SETTING in text and words in text
    assert "@" not in text and "@" not in words


def test_another_yes_does_not_end_the_alert_of_a_refusal_but_a_merge_does(github):
    """Else it would end and come again with every tick, each time as a new push to the owner."""
    good = Gh(answer=(0, json.dumps({"data": {"mergeBranch": {"mergeCommit": {"oid": HEAD}}}})))
    merge_author.read("o/r")
    for merge in (lambda: merge_author.merge_now(good, "o/r", "7", HEAD), lambda: merge_author.merge_branch(good, "o/other", "fix/x", "main", "m")):
        merges()["now"]()
        github.alarms.clear()
        for _ in range(3):
            merge_author.begin()
            assert merge_author.read("o/r") == (hzlib.OWNER_EMAIL, "") and not github.alarms  # it goes on trying
        merge()
        assert ("clear", "merge-author") in github.alarms and "refused" not in (statedir.root() / merge_author.KEPT).read_text()


def test_a_merge_ends_the_alert_of_a_no_that_can_no_longer_be_asked(github):
    github.answers = ["false"]
    assert merge_author.read("o/r")[1] == merge_author.CLOSED and github.alarms.pop()[1] == "ALERT"
    github.answers = ["unknown"]
    merge_author.begin()
    assert merge_author.read("o/r")[1] == "" and not github.alarms  # an unreadable answer holds nothing back and proves nothing
    assert merge_author.merge_now(Gh(), "o/r", "7", HEAD)[0] == 0 and github.alarms == [("clear", "merge-author")]


def test_a_merge_that_made_no_commit_and_another_refusal_prove_nothing(github):
    merges()["now"]()
    github.alarms.clear()
    merge_author.merge_branch(Gh(answer=(0, json.dumps({"data": {"mergeBranch": {"mergeCommit": None}}}))), "o/r", "fix/x", "main", "m")
    assert merges(message="Base branch was modified")["now"]() == "Base branch was modified"
    assert not github.alarms


def test_a_refusal_whose_alarm_cannot_be_written_still_says_why(github, monkeypatch):
    monkeypatch.setattr(merge_author.wire, "raise_alarm", lambda *said: 1 / 0)
    assert merge_author.SETTING in merges()["now"]()


def test_an_alarm_that_cannot_be_written_changes_nothing(github, monkeypatch):
    monkeypatch.setattr(merge_author.wire, "raise_alarm", lambda *said: 1 / 0)
    github.answers = ["false"]
    assert merge_author.read("o/r")[1] == merge_author.CLOSED


# ----------------------------------------------------------------------------- where a person reads it
def test_arming_says_why_github_refused(monkeypatch):
    monkeypatch.setattr(auto_arm.direct, "refusal", lambda *_: "")
    done = SimpleNamespace(returncode=1, stdout="", stderr="GraphQL: Invalid email address (enablePullRequestAutoMerge)\n")
    monkeypatch.setattr(hzlib, "_gh_process", lambda *args, timeout: done)  # `gh pr merge` says it on stderr alone
    armed, why = auto_arm.arm("o/r", "7", HEAD)
    assert not armed and "Invalid email address" in why and why.endswith("is on") and merge_author.SETTING in why
    monkeypatch.setattr(hzlib, "_gh_process", lambda *args, timeout: SimpleNamespace(returncode=0, stdout="", stderr=""))
    cleared = []
    monkeypatch.setattr(merge_author.wire, "clear_alarm", cleared.append)
    assert auto_arm.arm("o/r", "7", HEAD) == (True, "") and cleared == ["merge-author"]


def test_only_a_failed_merge_hands_out_what_gh_said_on_stderr(monkeypatch):
    monkeypatch.setattr(hzlib, "_gh_process", lambda *args, timeout: SimpleNamespace(returncode=1, stdout="", stderr="gh: Not Found"))
    assert hzlib.gh("pr", "merge", "7") == (1, "gh: Not Found") and hzlib.gh("api", "x") == (1, "")


def green_row(detail):
    row = {"key": "7", "pr": "7", "repo": hzlib.CORE, "status": "queued", "reviewed_head": HEAD, "green_waiting_since": 1, "detail": detail}
    alarms = []
    wire = SimpleNamespace(raise_alarm=lambda *said: alarms.append(said), clear_alarm=lambda key: alarms.append(("clear", key)))
    q = SimpleNamespace(load=lambda: {"items": [row]}, update=lambda *_a, **_k: None, wire=wire, freeze_holder=lambda: "")
    return q, row, alarms


def test_a_closed_setting_is_one_alert_and_not_one_for_every_green_pr(monkeypatch):
    monkeypatch.setattr(auto_arm, "green_checks", lambda info, repo: True)
    monkeypatch.setattr(auto_arm, "clearing_command", lambda q, row: "sm why 7")
    monkeypatch.setattr(auto_arm.branch_update, "log_of", lambda q, row: "")
    info = {"state": "OPEN", "headRefOid": HEAD}
    q, row, alarms = green_row(f"auto-merge not armed: {merge_author.CLOSED}")
    auto_arm.watch_green(q, row, info, 9e9)
    assert alarms == [("clear", "queue-green:7")]
    q, row, alarms = green_row("auto-merge not armed: something else")
    auto_arm.watch_green(q, row, info, 9e9)
    assert [said[:2] for said in alarms] == [("queue-green:7", "ALERT")]
