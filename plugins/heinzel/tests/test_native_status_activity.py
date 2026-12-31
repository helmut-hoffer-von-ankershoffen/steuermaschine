"""`sm status --activity`: pull requests and beads of today and this week, the open PRs by state, the 14-day trend,
and the cache. GitHub and the tracker are the fake gh (bd answers through the same runner); no process, no network."""

import json
from datetime import datetime

from test_native_status import FIXTURE, runtime_for

from steuermaschine.github import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native.status_lib import activity

NOW = float(FIXTURE["now"])
OWNER = "helmut-hoffer-von-ankershoffen"
H = 3600
REPOS = ["heinzel", "heinzel-plugins", "steuermaschine", "heinzel-acme"]


def iso(seconds_ago):
    return datetime.fromtimestamp(NOW - seconds_ago).astimezone().isoformat()


def today_hours():
    """Hours since local midnight of NOW (a 'today' stamp must be younger)."""
    return (NOW - activity.midnight(NOW)) / H


def search(nodes):
    return {"data": {"search": {"pageInfo": {"hasNextPage": False, "endCursor": ""}, "nodes": nodes}}}


def pr_node(repo, number, merged=None, created=None):
    return {"number": number, "repository": {"nameWithOwner": f"{OWNER}/{repo}"}, "mergedAt": iso(merged) if merged is not None else None,
            "createdAt": iso(created if created is not None else 20 * 86400)}


def open_pr(number, state="CLEAN", draft=False, failing=False, labels=(), age=5 * H, title=None):
    runs = [{"__typename": "CheckRun", "name": "CI OK", "status": "COMPLETED", "conclusion": "FAILURE" if failing else "SUCCESS"}]
    return {"number": number, "isDraft": draft, "mergeStateStatus": state, "title": title or f"feat: pull request {number}", "body": "",
            "createdAt": iso(age), "updatedAt": iso(age), "labels": {"nodes": [{"name": n} for n in labels]},
            "commits": {"nodes": [{"commit": {"committedDate": iso(age), "statusCheckRollup": {"contexts": {"nodes": runs}}}}]}}


def listing(*nodes):
    return {"data": {"repository": {"pullRequests": {"nodes": list(nodes)}}}}


def bead(id_, status="open", priority=2, created=10 * 86400, closed=None, labels=("feature", "core"), title="A bead"):
    row = {"id": f"hm-{id_}", "title": title, "status": status, "priority": priority, "issue_type": "task", "created_at": iso(created), "labels": list(labels)}
    if closed is not None:
        row["closed_at"] = iso(closed)
    return row


def world(fake=None):
    fake = fake or FakeGh()
    early = min(1.0, today_hours() / 2) * H  # inside today
    fake.on("q=is:pr is:merged", search([pr_node("heinzel", 1, merged=early), pr_node("heinzel", 2, merged=3 * 86400),
                                         pr_node("heinzel-plugins", 3, merged=10 * 86400), pr_node("elsewhere", 4, merged=early)]))
    fake.on("q=created:", search([pr_node("heinzel", 5, created=early), pr_node("steuermaschine", 6, created=2 * 86400)]))
    fake.on("-F repo=heinzel", listing(open_pr(10), open_pr(11, state="BLOCKED", failing=True, age=30 * H), open_pr(12, labels=("hold",)), open_pr(13, draft=True)))
    fake.on("-F repo=heinzel-plugins", listing(open_pr(20, state="DIRTY")))
    fake.on("-F repo=steuermaschine", listing())
    fake.on("-F repo=heinzel-acme", listing())
    for name in REPOS:
        rows = [{"tag_name": "v1.2.0", "published_at": iso(H), "draft": False, "html_url": "https://example/r"},
                {"tag_name": "v1.3.0", "published_at": None, "draft": True}] if name == "heinzel" else []
        fake.on(f"repos/{OWNER}/{name}/releases?per_page=100", rows)
    fake.on("list --status all --json", [bead("a1", priority=1, created=6 * 86400, labels=("bug", "core"), title="Oldest urgent"),
                                         bead("a2", priority=0, created=early, labels=("bug", "sm")),
                                         bead("a3", status="in_progress", priority=2, labels=("feature", "plugin")),
                                         bead("a4", status="closed", priority=1, created=9 * 86400, closed=early, labels=("chore", "core")),
                                         bead("a5", status="closed", created=20 * 86400, closed=5 * 86400, labels=("chore", "site")),
                                         bead("a6", status="deferred", priority=1, created=40 * 86400)])
    return fake


def run(tmp_path, fake, *args, **settings):
    settings.setdefault("coord_document", str(tmp_path / "AGENTS.md"))
    settings.setdefault("coord_bead_prefix", "hm-")
    return invoke(runtime_for(tmp_path, fake, **settings), ["status", "--activity", *args])


def test_pull_requests_today_week_open_states_and_urls(tmp_path):
    fake = world()
    out = run(tmp_path, fake, "--format", "json")
    assert out.exit_code == 0, out.stdout
    prs = json.loads(out.stdout)["prs"]
    assert (prs["merged_today"], prs["merged_week"], prs["opened_today"], prs["opened_week"]) == (1, 2, 1, 2)
    assert prs["open"] == {"ready": 1, "needs_work": 2, "pending": 0, "held": 1, "draft": 1}
    core = next(r for r in prs["repos"] if r["repo"] == f"{OWNER}/heinzel")
    assert (core["merged_today"], core["merged_week"], core["ready"], core["needs_work"], core["held"]) == (1, 2, 1, 1, 1)
    assert [r["repo"] for r in prs["repos"]] == [f"{OWNER}/{r}" for r in REPOS]
    assert [(m["repo"].split("/")[1], m["number"]) for m in prs["merged_list"]] == [("heinzel", 1), ("heinzel", 2), ("heinzel-plugins", 3)]
    assert [(r["tag"], r["url"]) for r in json.loads(out.stdout)["releases"]] == [("v1.2.0", "https://example/r")]
    shown = {(o["repo"].split("/")[1], o["number"]): o for o in prs["open_list"]}
    assert (("heinzel", 13) not in shown) and shown[("heinzel", 11)]["why"] == "CI red: CI OK" and shown[("heinzel", 11)]["age_hours"] == 30
    assert shown[("heinzel-plugins", 20)]["why"] == "merge state DIRTY" and shown[("heinzel", 12)]["state"] == "held"
    assert shown[("heinzel", 10)]["url"] == f"https://github.com/{OWNER}/heinzel/pull/10" and shown[("heinzel", 10)]["title"] == "feat: pull request 10"
    assert [o["state"] for o in prs["open_list"]][:2] == ["needs work", "needs work"]  # what to act on first
    assert not fake.writes()


def test_activity_keeps_only_the_bot_flag_for_open_and_merged_pulls(tmp_path):
    fake = world()
    fake.on("-F repo=heinzel", listing(open_pr(10) | {"author": {"__typename": "Bot", "login": "fixture-app"}},
                                       open_pr(11) | {"author": {"__typename": "User", "login": "fixture-person"}},
                                       open_pr(12) | {"author": None}))
    fake.on("q=is:pr is:merged", search([pr_node("heinzel", 13, merged=H) | {
        "author": {"__typename": "User", "login": "fixture-automation[bot]"}}]))
    answer = run(tmp_path, fake, "--format", "json").stdout
    prs = json.loads(answer)["prs"]
    assert {row["number"]: row["author_is_bot"] for row in prs["open_list"]} == {10: True, 11: False, 12: None, 20: None}
    assert [row["author_is_bot"] for row in prs["merged_list"]] == [True]
    assert "fixture-" not in answer
    assert sum("graphql" in call for call in fake.lines()) == 2 + len(REPOS)
    assert sum("author { __typename login }" in call for call in fake.lines()) == 2 + len(REPOS)


def test_beads_flow_priorities_kinds_oldest_urgent_and_repos(tmp_path):
    data = json.loads(run(tmp_path, world(), "--format", "json").stdout)
    beads = data["beads"]
    assert (beads["opened_today"], beads["closed_today"], beads["opened_week"], beads["closed_week"]) == (1, 1, 2, 2)
    assert beads["open_by_priority"] == {"P0": 1, "P1": 1, "P2": 1, "P3": 0}  # deferred and closed beads are not open
    assert beads["open_by_kind"] == {"bug": 2, "feature": 1}
    assert beads["oldest_urgent"] == {"id": "a1", "priority": 1, "title": "Oldest urgent", "age_days": 6.0}
    repos = {r["repo"]: r for r in beads["repos"]}
    assert repos[f"{OWNER}/heinzel"] == {"repo": f"{OWNER}/heinzel", "open": 1, "opened_today": 0, "closed_today": 1}
    assert repos[f"{OWNER}/steuermaschine"]["opened_today"] == 1 and repos["site"]["open"] == 0  # an unmapped label stays as it is


def test_trend_is_fourteen_local_days_oldest_first(tmp_path):
    trend = json.loads(run(tmp_path, world(), "--format", "json").stdout)["trend"]
    assert len(trend) == 14 and trend[-1]["date"] == activity.day_of(NOW) and trend[0]["date"] < trend[-1]["date"]
    by_day = {d["date"]: d for d in trend}
    assert by_day[activity.day_of(NOW)] == {"date": activity.day_of(NOW), "merged": 1, "beads_closed": 1}
    assert by_day[activity.day_of(NOW - 10 * 86400)]["merged"] == 1 and by_day[activity.day_of(NOW - 5 * 86400)]["beads_closed"] == 1


def test_one_github_pass_then_the_cache(tmp_path):
    fake = world()
    first = run(tmp_path, fake, "--format", "json").stdout
    asked = len(fake.calls)
    assert sum("graphql" in line for line in fake.lines()) == 2 + len(REPOS)
    assert run(tmp_path, fake, "--format", "json").stdout == first and len(fake.calls) == asked  # within the minute: no read
    run(tmp_path, fake, "--format", "json", status_activity_cache_seconds=0)
    assert len(fake.calls) > asked


def test_a_failed_read_is_unknown_and_not_cached(tmp_path):
    fake = world()
    fake.on("q=is:pr is:merged", 502)
    data = json.loads(run(tmp_path, fake, "--format", "json").stdout)
    assert data["unknown"] and data["unknown"][0].startswith("merged pull requests:") and data["prs"]["merged_today"] == 0
    asked = len(fake.calls)
    run(tmp_path, fake, "--format", "json")
    assert len(fake.calls) > asked  # an incomplete answer is read again


def test_text_view_and_activity_is_a_view_of_its_own(tmp_path):
    out = run(tmp_path, world())
    assert out.exit_code == 0 and out.stdout.startswith("PRs    today: 1 merged, 1 opened") and "TREND" in out.stdout
    assert run(tmp_path, world(), "--prs").exit_code == 2


def test_search_follows_pages_and_says_why_it_stopped():
    first = {"data": {"search": {"pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": [{"number": 1}, {"x": 1}]}}}
    fake = FakeGh().on("q=x", first).on("after=c1", search([{"number": 2}]))
    assert activity.search(Gh(fake), "x") == ([{"number": 1}, {"number": 2}], "")
    assert activity.search(Gh(FakeGh().on("q=y", {"data": {}})), "y") == ([], "no search results in the answer")
    nodes, why = activity.search(Gh(FakeGh().on("q=z", first)), "z")
    assert len(nodes) == activity.MAX_PAGES and why.startswith("more than")
    assert activity.epoch("not a time") is None and activity.epoch("") is None


def test_the_cache_ignores_a_broken_file_and_a_place_it_cannot_write(tmp_path):
    (tmp_path / "broken.json").write_text("{")
    found = activity.Activity(read_at="now")
    assert activity.cached(tmp_path / "broken.json", 60, NOW, lambda: found) is found
    blocked = tmp_path / "file"
    blocked.write_text("")
    assert activity.cached(blocked / "sub" / "a.json", 60, NOW, lambda: found) is found  # its folder cannot be made


def test_an_unreadable_tracker_is_unknown(tmp_path):
    fake = world()
    fake.on("list --status all --json", 1)
    data = json.loads(run(tmp_path, fake, "--format", "json", status_activity_cache_seconds=0).stdout)
    assert any(u.startswith("beads: ") for u in data["unknown"]) and data["beads"]["open_by_priority"]["P0"] == 0
    assert data["beads"]["read"] is False and data["beads"]["tracker"] == "beads"  # the zeros are no count: a reader shows unknown


def release_page(first, count, age_days):
    return [{"tag_name": f"v1.0.{first + i}", "published_at": iso(age_days * 86400 + i), "draft": False, "html_url": ""}
            for i in range(count)]


def release_tags(out):
    return [r["tag"] for r in json.loads(out.stdout)["releases"]]


def test_releases_are_read_back_90_days_and_the_older_pages_are_kept(tmp_path):
    fake = world()
    base = f"repos/{OWNER}/heinzel/releases?per_page=100"
    fake.on(base, release_page(0, 100, 1))
    fake.on(f"{base}&page=2", release_page(100, 100, 30))
    fake.on(f"{base}&page=3", release_page(200, 100, 95))  # past 90 days: no page 4
    out = run(tmp_path, fake, "--format", "json", status_activity_cache_seconds=60)
    assert out.exit_code == 0, out.stdout
    assert len(release_tags(out)) == 300
    assert not any("page=4" in " ".join(map(str, call)) for call in fake.calls)
    assert json.loads(out.stdout)["releases_cut"] == []
    # the answer's own cache has run out, the older pages' has not: only the newest page is read again
    for name in tmp_path.rglob("status-activity.json"):
        name.unlink()
    fake.calls.clear()
    again = run(tmp_path, fake, "--format", "json", status_activity_cache_seconds=60)
    assert release_tags(again) == release_tags(out)
    assert not any("releases?per_page=100&page=" in " ".join(map(str, call)) for call in fake.calls)


def test_a_release_page_that_cannot_be_read_is_named(tmp_path):
    fake = world()
    base = f"repos/{OWNER}/heinzel/releases?per_page=100"
    fake.on(base, release_page(0, 100, 1))
    fake.on(f"{base}&page=2", 500)
    out = run(tmp_path, fake, "--format", "json")
    assert len(release_tags(out)) == 100
    assert any(why.startswith(f"releases of {OWNER}/heinzel") for why in json.loads(out.stdout)["unknown"])


def test_a_list_that_hits_the_page_limit_is_named_as_cut(tmp_path):
    fake = world()
    base = f"repos/{OWNER}/heinzel/releases?per_page=100"
    fake.on(base, release_page(0, 100, 1))
    for number in range(2, activity.RELEASE_PAGES + 1):
        fake.on(f"{base}&page={number}", release_page(100 * (number - 1), 100, 2))
    out = run(tmp_path, fake, "--format", "json")
    assert json.loads(out.stdout)["releases_cut"] == [f"{OWNER}/heinzel"]
    assert len(release_tags(out)) == 100 * activity.RELEASE_PAGES


def test_a_page_full_of_drafts_is_not_the_newest_page(tmp_path):
    """GitHub puts every draft first. With a hundred of them the newest releases stood on a page that was read once in a while only."""
    fake, base = world(), f"repos/{OWNER}/heinzel/releases?per_page=100"
    fake.on(base, [{**row, "draft": True, "published_at": None} for row in release_page(500, 100, 1)])
    fake.on(f"{base}&page=2", release_page(0, 100, 1)).on(f"{base}&page=3", release_page(100, 100, 95))
    out = run(tmp_path, fake, "--format", "json", status_activity_cache_seconds=60)
    assert len(release_tags(out)) == 200 and json.loads(out.stdout)["releases_cut"] == []
    for name in tmp_path.rglob("status-activity.json"):
        name.unlink()
    fake.calls.clear()
    assert release_tags(run(tmp_path, fake, "--format", "json", status_activity_cache_seconds=60)) == release_tags(out)
    asked = [" ".join(map(str, call)) for call in fake.calls]
    assert any("&page=2" in line for line in asked) and not any("&page=3" in line for line in asked)


def test_open_bugs_per_priority_and_their_history_are_rebuilt_from_created_and_closed_times(tmp_path):
    fake = world()
    fake.on("list --status all --json", [bead("b1", priority=1, created=6 * 86400, labels=("bug", "core")), bead("b2", priority=0, created=3 * 86400, labels=("bug", "sm")),
                                         bead("b3", status="closed", priority=2, created=10 * 86400, closed=2 * 86400, labels=("bug", "core")),
                                         bead("b4", priority=2, created=4 * 86400, labels=("feature", "core"))])
    beads = json.loads(run(tmp_path, fake, "--format", "json").stdout)["beads"]
    assert beads["open_bugs_by_priority"] == {"P0": 1, "P1": 1, "P2": 0, "P3": 0}  # the feature is no bug, the closed bug is not open
    history = beads["bug_history"]
    assert len(history) == activity.BUG_DAYS and history[-1]["date"] == activity.day_of(NOW) and "tracker" in beads["bug_history_note"]
    by_day = {d["date"]: d for d in history}
    assert (by_day[activity.day_of(NOW)]["P0"], by_day[activity.day_of(NOW)]["P1"], by_day[activity.day_of(NOW)]["P2"]) == (1, 1, 0)
    assert by_day[activity.day_of(NOW - 8 * 86400)] == {"date": activity.day_of(NOW - 8 * 86400), "P0": 0, "P1": 0, "P2": 1, "P3": 0,
                                                        "opened": 0, "closed": 0}  # only the later closed bug exists
    assert by_day[activity.day_of(NOW - 4 * 86400)]["P1"] == 1 and by_day[activity.day_of(NOW - 4 * 86400)]["P0"] == 0
    assert by_day[activity.day_of(NOW - 1 * 86400)]["P2"] == 0  # closed 2 days ago


def test_bugs_in_progress_count_as_not_closed_and_are_split_by_status(tmp_path):
    fake = world()
    fake.on("list --status all --json", [bead("b1", status="in_progress", priority=0, created=3 * 86400, labels=("bug", "core")),
                                         bead("b2", status="in_progress", priority=1, created=2 * 86400, labels=("bug", "sm")),
                                         bead("b3", status="in_progress", priority=1, created=2 * 86400, labels=("bug", "sm")),
                                         bead("b4", status="closed", priority=2, created=5 * 86400, closed=1 * 86400, labels=("bug", "core"))])
    beads = json.loads(run(tmp_path, fake, "--format", "json").stdout)["beads"]
    assert beads["contract"] == activity.BEADS_CONTRACT == 2 and beads["read"] is True and beads["tracker"] == "beads"
    assert beads["open_bugs_by_priority"] == {"P0": 1, "P1": 2, "P2": 0, "P3": 0}  # every bug is in progress, none open: all are shown
    assert beads["bugs_by_status"]["in_progress"] == {"P0": 1, "P1": 2, "P2": 0, "P3": 0}
    assert sum(beads["bugs_by_status"]["open"].values()) == 0
    by_day = {d["date"]: d for d in beads["bug_history"]}
    assert by_day[activity.day_of(NOW - 2 * 86400)]["opened"] == 2 and by_day[activity.day_of(NOW - 1 * 86400)]["closed"] == 1
    assert sum(d["opened"] for d in beads["bug_history"]) == 4 and sum(d["closed"] for d in beads["bug_history"]) == 1


def test_an_unread_tracker_sends_no_bug_counts_so_an_older_reader_shows_none(tmp_path):
    fake = world()
    fake.on("list --status all --json", 1)
    beads = json.loads(run(tmp_path, fake, "--format", "json", status_activity_cache_seconds=0).stdout)["beads"]
    assert beads["read"] is False and beads["open_bugs_by_priority"] == {} and beads["bugs_by_status"] == {}
    assert "bug" not in beads["open_by_kind"]  # heinzel-sm 0.4.5 falls back to this count: absent, it says "not yet"


def test_an_empty_tracker_list_is_unknown_not_zero(tmp_path):
    fake = world()
    fake.on("list --status all --json", [])
    data = json.loads(run(tmp_path, fake, "--format", "json", status_activity_cache_seconds=0).stdout)
    assert data["beads"]["read"] is False and any(u.startswith("beads: ") and "empty list" in u for u in data["unknown"])


def test_a_warning_on_the_trackers_stderr_does_not_break_the_list(tmp_path):
    fake = world()
    rows = [bead("w1", status="in_progress", priority=0, labels=("bug", "core"))]
    fake.on("list --status all --json", Result(0, json.dumps(rows), "warning: the database lock was busy, retried"))
    data = json.loads(run(tmp_path, fake, "--format", "json", status_activity_cache_seconds=0).stdout)
    assert data["unknown"] == [] and data["beads"]["open_bugs_by_priority"]["P0"] == 1


def test_a_cache_of_an_sm_before_contract_2_is_read_again(tmp_path):
    old = activity.Activity(read_at="then").model_dump(mode="json")
    del old["beads"]["contract"]
    path = tmp_path / "status-activity.json"
    path.write_text(json.dumps({"at": NOW, "activity": old}))
    fresh = activity.Activity(read_at="now")
    assert activity.cached(path, 60, NOW, lambda: fresh) is fresh
    current = tmp_path / "current.json"
    current.write_text(json.dumps({"at": NOW, "activity": fresh.model_dump(mode="json")}))
    assert activity.cached(current, 60, NOW, lambda: activity.Activity(read_at="never")).read_at == "now"
