"""`sm status --stats` and its hidden twin `sm pr stats`: counts, throughput and the reason per PR from one batched
search answer of the fake gh, the queue state file read as it is. No process, no network, no lock."""

import json
from datetime import UTC, datetime

from test_native_status import FIXTURE, runtime_for

from steuermaschine.github.testing import FakeGh
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native.status_lib import prstats

NOW = float(FIXTURE["now"])
OWNER = "helmut-hoffer-von-ankershoffen"
H = 3600


def iso(seconds_ago):
    return datetime.fromtimestamp(NOW - seconds_ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def checks(*conclusions):
    nodes = [{"__typename": "CheckRun", "name": f"Job {i}", "status": "COMPLETED" if c != "RUNNING" else "IN_PROGRESS", "conclusion": None if c == "RUNNING" else c}
             for i, c in enumerate(conclusions)]
    nodes.append({"__typename": "CheckRun", "name": "review", "status": "COMPLETED", "conclusion": "FAILURE"})  # advisory: never decides
    return {"nodes": [{"commit": {"oid": "a" * 40, "statusCheckRollup": {"contexts": {"nodes": nodes}}}}]}


def open_node(repo, number, age, ci=("SUCCESS",), draft=False, state="CLEAN", mergeable="MERGEABLE", login="someone", kind="User", threads=0):
    return {"number": number, "title": f"feat: {number}", "isDraft": draft, "createdAt": iso(age), "mergeable": mergeable, "mergeStateStatus": state,
            "repository": {"nameWithOwner": f"{OWNER}/{repo}"}, "author": {"login": login, "__typename": kind},
            "reviewThreads": {"nodes": [{"isResolved": False, "path": "a.py", "line": 3}] * threads}, "commits": checks(*ci)}


def merged_node(repo, number, opened, merged, ci=("SUCCESS",)):
    return {"number": number, "createdAt": iso(opened), "mergedAt": iso(merged), "repository": {"nameWithOwner": f"{OWNER}/{repo}"}, "commits": checks(*ci)}


def page(nodes, more=False, cursor="c1"):
    return {"data": {"search": {"pageInfo": {"hasNextPage": more, "endCursor": cursor}, "nodes": nodes}}}


OPEN = [open_node("heinzel", 10, 2 * H),  # green, clean, queued
        open_node("heinzel", 11, 30 * H, ci=("FAILURE", "SUCCESS")),
        open_node("heinzel", 12, 3 * 86400, state="DIRTY", mergeable="CONFLICTING"),
        open_node("heinzel-plugins", 5, 9 * 86400, ci=("RUNNING",), state="BEHIND", login="dependabot", kind="Bot"),
        open_node("steuermaschine", 7, H, ci=(), draft=True, state="DRAFT", mergeable="UNKNOWN"),
        open_node("heinzel-plugins", 6, 5 * H, state="BLOCKED", threads=1)]
MERGED = [merged_node("heinzel", 1, 5 * H, 2 * H), merged_node("heinzel", 2, 3 * 86400, 2 * 86400, ci=("FAILURE",)),
          merged_node("heinzel-plugins", 3, 4 * H, 3 * H), merged_node("heinzel", 4, 30 * 86400, 20 * 86400)]  # #4: outside the window
CLOSED = [{"number": 9, "closedAt": iso(10 * H), "repository": {"nameWithOwner": f"{OWNER}/heinzel-acme"}},
          {"number": 8, "closedAt": iso(3 * 86400), "repository": {"nameWithOwner": f"{OWNER}/heinzel"}}]


def gh_with(open_nodes=OPEN, merged=MERGED, closed=CLOSED, main="success"):
    fake = FakeGh()
    fake.on("q=is:pr is:open", page(open_nodes) if isinstance(open_nodes, list) else open_nodes)
    fake.on("q=is:pr is:merged", page(merged))
    fake.on("q=is:pr is:closed", page(closed))
    fake.on("run list", [{"status": "completed", "conclusion": main, "databaseId": 1, "headSha": "b" * 40, "attempt": 1}])
    return fake


def with_queue(tmp_path):
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "queue.json").write_text(json.dumps({"items": [
        {"key": "10", "repo": f"{OWNER}/heinzel", "pr": "10", "status": "queued"},
        {"key": "11", "repo": f"{OWNER}/heinzel", "pr": "11", "status": "merged"},
        {"key": "plugins #6", "repo": f"{OWNER}/heinzel-plugins", "pr": "6", "status": "needs work", "detail": "red after push"}]}))
    return tmp_path


def run(tmp_path, fake, *args, **settings):
    return invoke(runtime_for(with_queue(tmp_path), fake, **settings), [*args])


def test_first_line_is_the_open_count_and_the_table_counts_every_bucket(tmp_path):
    fake = gh_with()
    out = run(tmp_path, fake, "status", "--stats")
    assert out.exit_code == 0, out.stdout
    lines = out.stdout.splitlines()
    assert lines[0] == "open PRs: 6 (1 draft, 1 bot, 1 dependabot)"
    assert lines[1].split() == prstats.HEAD
    rows = {line.split()[0]: line.split() for line in lines[2:6]}
    assert rows["heinzel"][1:] == ["3", "0", "0", "1", "1", "1", "0", "2", "1", "0", "0", "2", "0", "1", "1", "1", "2", "1"]
    assert rows["heinzel-plugins"][1:8] == ["2", "0", "1", "1", "0", "0", "1"] and rows["heinzel-plugins"][8:12] == ["1", "0", "1", "0"]
    assert rows["steuermaschine"][1:3] == ["1", "1"] and rows["heinzel-acme"][-1] == "1"
    assert not fake.writes() and sum("graphql" in line for line in fake.lines()) == 3


def test_throughput_median_and_red_rate_cover_seven_days_only(tmp_path):
    fake = gh_with()
    data = json.loads(run(tmp_path, fake, "status", "--stats", "--format", "json").stdout)
    assert (data["merged_24h"], data["merged_7d"], data["closed_24h"], data["closed_7d"]) == (2, 3, 1, 2)
    assert data["median_merge_seconds_7d"] == 3 * H  # spans 3h, 1d, 1h
    assert data["merged_red_7d"] == 1 and abs(data["ci_red_rate_7d"] - 1 / 3) < 1e-9
    assert "merged with red CI 7d: 1 of 3 (33%)" in run(tmp_path, gh_with(), "status", "--stats").stdout


def test_reason_per_pr_is_the_why_verdict_with_the_queue_entry(tmp_path):
    data = json.loads(run(tmp_path, gh_with(), "status", "--stats", "--format", "json").stdout)
    why = {(p["repo"], p["number"]): (p["queue"], p["why"]) for p in data["prs"]}
    assert why[("heinzel", 10)] == ("queued", "ready: waits for the next 5 minute batch")
    assert why[("heinzel", 11)][0] == "merged" and why[("heinzel", 11)][1].startswith("required check not green: Job 0")
    assert why[("heinzel", 12)][1] == "GitHub mergeStateStatus DIRTY"
    assert why[("heinzel-plugins", 5)][1].startswith("required check not green: Job 0")  # still running
    assert "unresolved review thread" in why[("heinzel-plugins", 6)][1]
    assert data["reasons"]["required check not green"] == 2 and "GitHub mergeStateStatus DRAFT" not in data["reasons"]
    assert [p["number"] for p in data["prs"]] == [5, 12, 11, 6, 10, 7]  # oldest first


def test_a_red_main_holds_every_core_pr_but_not_another_repository(tmp_path):
    fake = gh_with([open_node("heinzel", 10, H), open_node("heinzel-plugins", 2, H)], [], [], main="failure")
    data = json.loads(run(tmp_path, fake, "status", "--stats", "--format", "json").stdout)
    assert data["prs"][0]["why"] == "main's latest run is not green for the queue"
    assert data["prs"][1]["why"].startswith("not in the queue")


def test_pages_are_followed_per_search_and_a_search_reads_only_its_own_kind(tmp_path):
    fake = gh_with()
    fake.on("q=is:pr is:open", page(OPEN[:2], more=True, cursor="NEXT"), page(OPEN[2:3]))
    data = json.loads(run(tmp_path, fake, "status", "--stats", "--format", "json").stdout)
    opened = [c for c in fake.calls if any(a.startswith("q=is:pr is:open") for a in c)]
    assert data["open"] == 3 and len(opened) == 2 and "after=NEXT" in opened[1] and "after=NEXT" not in opened[0]
    assert len([c for c in fake.calls if "graphql" in c]) == 4 and all(a.startswith("query=") and "reviewThreads" not in a for c in fake.calls
                                                                       if "q=is:pr is:closed" in " ".join(c) for a in c if a.startswith("query="))


def test_repo_filter_names_the_search_and_refuses_an_unknown_name(tmp_path):
    fake = gh_with([open_node("heinzel-plugins", 5, H)], [], [])
    out = run(tmp_path, fake, "status", "--stats", "--repo", "heinzel-plugins")
    assert out.exit_code == 0 and out.stdout.splitlines()[0] == "open PRs: 1 (0 draft, 0 bot, 0 dependabot)"
    assert [f"q=is:pr is:open repo:{OWNER}/heinzel-plugins"] == [a for c in fake.calls for a in c if a.startswith("q=is:pr is:open")] and not any("run list" in " ".join(c) for c in fake.calls)
    bad = run(tmp_path, gh_with(), "status", "--stats", "--repo", "nope")
    assert bad.exit_code == 2 and "not one of heinzel, heinzel-plugins" in bad.stdout + bad.stderr


def test_configured_repositories_with_another_owner_and_the_hidden_twin(tmp_path):
    fake = gh_with([], [], [])
    out = run(tmp_path, fake, "pr", "stats", status_stats_repos=["heinzel", "other/thing"])
    assert out.exit_code == 0 and out.stdout.splitlines()[0] == "open PRs: 0"
    assert f"q=is:pr is:open repo:{OWNER}/heinzel repo:other/thing" in [a for c in fake.calls for a in c]
    assert [line.split()[0] for line in out.stdout.splitlines()[2:4]] == ["heinzel", "thing"]


def test_a_failed_search_is_unknown_never_zero(tmp_path):
    out = run(tmp_path, gh_with(open_nodes=502), "status", "--stats")
    lines = out.stdout.splitlines()
    assert out.exit_code == 0 and lines[0] == "open PRs: unknown (GitHub did not answer the search)"
    assert lines[1].startswith("UNKNOWN  open pull requests:") and "504" not in lines[0]
    fake = gh_with()
    fake.on("q=is:pr is:merged", 502)
    data = json.loads(run(tmp_path, fake, "status", "--stats", "--format", "json").stdout)
    assert data["open"] == 6 and data["unknown"][0].startswith("merged pull requests:")


def test_a_long_reason_is_clipped_in_text_and_whole_in_json(tmp_path):
    many = tuple("FAILURE" for _ in range(40))
    fake = gh_with([open_node("heinzel", 3, H, ci=many)], [], [])
    line = run(tmp_path, fake, "status", "--stats").stdout.splitlines()[-1]
    assert line.endswith("...") and len(line) < 200
    assert "Job 39" in json.loads(run(tmp_path, gh_with([open_node("heinzel", 3, H, ci=many)], [], []), "status", "--stats", "--format", "json").stdout)["prs"][0]["why"]


def test_stats_is_its_own_view(tmp_path):
    for args in (["--stats", "--prs"], ["--stats", "--write"], ["--repo", "heinzel"]):
        assert run(tmp_path, gh_with(), "status", *args).exit_code == 2


def test_buckets_at_their_edges():
    assert [prstats.age_bucket(s) for s in (0, 86399, 86400, 2 * 86400, 7 * 86400)] == ["<1d", "<1d", "1-2d", "2-7d", ">7d"]
    assert prstats.reason_class("queue says needs work (red): re-ship") == "queue says needs work"
    assert prstats.merge_class({"mergeStateStatus": "BEHIND", "mergeable": "MERGEABLE"}) == "behind"
