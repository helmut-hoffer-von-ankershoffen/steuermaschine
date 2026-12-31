"""`sm flow` on a made-up day: the JSON is the contract of docs/flow.md, the text is for people."""

import json
import re
from datetime import datetime

import flow_kit
import pytest
from coord_kit import app_runtime
from flow_kit import MIN, NOW, ago, core, iso, line

from steuermaschine.testing import FakeCommands, invoke
from steuermaschine_heinzel.native.flow_lib import changes, facts, model, picture, record, words

IDS = ["asked", "building", "review", "checks", "queue", "main", "candidate", "released"]
UNITS = {"lead_time": "min", "ask_to_candidate": "min", "candidates_per_hour": "per hour", "first_try_green": "share", "reruns_per_merge": "per merge",
         "bugs_open": "bugs", "bugs_found_by_owner": "bugs", "agents_busy": "agents", "vms_busy": "VMs"}


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    folder.mkdir()
    monkeypatch.setattr(record.statedir, "root", lambda: folder)
    monkeypatch.setattr(record.statedir, "path", lambda *parts: folder.joinpath(*parts))
    return folder


def run(tmp_path, *args):
    commands = FakeCommands()
    rt = app_runtime(tmp_path, commands)
    assert rt.providers.clock.now() == NOW
    done = invoke(rt, [*args])
    assert done.exit_code == 0, done.stderr
    assert commands.calls == []  # it asks nobody
    return done.stdout


@pytest.fixture
def day(tmp_path, state):
    flow_kit.fill(state, tmp_path)
    return json.loads(run(tmp_path, "--format", "json", "flow"))


def time(text):
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", text), text
    return datetime.fromisoformat(text)


def check(answer):
    """The rules of the contract, each as one assertion."""
    assert answer["format"] == 1 and time(answer["since"]) < time(answer["as_of"])
    assert [row["id"] for row in answer["stations"]] == IDS and all(row["title"] for row in answer["stations"])
    for row in answer["stations"]:
        assert all(row[name] is None or row[name] >= 0 for name in ("count", "oldest_minutes", "median_minutes", "median_before", "left"))
    workers, items = {w["key"]: w for w in answer["workers"]}, {i["key"]: i for i in answer["items"]}
    assert len(items) == len(answer["items"]) <= 200 and len(workers) == len(answer["workers"]) <= 200
    for item in items.values():
        assert 1 <= len(item["key"]) <= 120 and 1 <= len(item["title"]) <= 400 and item["station"] in IDS
        stops = [(stop["station"], time(stop["at"])) for stop in item["trail"]]
        assert stops[-1] == (item["station"], time(item["since"])) and [at for _, at in stops] == sorted(at for _, at in stops)
        assert item["kind"] in ("bug", "feature", "chore", "release", None) and item["asked_by"] in ("owner", "agent", None)
        assert item["repo"] in ("core", "plugins", "sm", "apple", "management", None) and (item["pr"] is None or item["pr"] > 0)
        assert item["stuck"] is None or (0 < len(item["stuck"]) <= 400 and not item["stuck"].endswith("."))
        assert item["worker"] is None or item["worker"] in workers
        assert item["sha"] is None or re.fullmatch(r"[0-9a-f]{7,64}", item["sha"])
        assert item["priority"] in (0, 1, 2, 3, 4, None) and len(item["branch"] or "") <= 120
    for one in workers.values():
        assert one["kind"] in ("agent", "machine", "vm", "loop") and one["state"] in ("busy", "idle", "off") and one["title"]
        assert one["places"] is None or (one["kind"] == "machine" and 0 <= one["places"] <= 64)
        assert one["since"] is None or time(one["since"])
    assert len({c["version"] for c in answer["candidates"]}) == len(answer["candidates"]) <= 200
    for one in answer["candidates"]:
        assert one["state"] in ("building", "published", "accepted", "rejected") and time(one["at"]) and isinstance(one["holds"], list)
        assert one["began"] is None or time(one["began"]) <= time(one["at"])
        assert one["published"] is None or time(one["published"]) <= time(one["at"])
    trains = {c["version"]: c["holds"] for c in answer["candidates"]}
    assert all(i["key"] in trains[i["version"]] for i in items.values() if i["version"] in trains)
    assert {name: row["unit"] for name, row in answer["measures"].items()} == UNITS
    assert all(time(row["at"]) and (row["merged"] is None or row["merged"] >= 0) for row in answer["hours"])
    assert answer["slowest"] is None or (answer["slowest"]["station"] in IDS and 0 <= answer["slowest"]["share"] <= 1)
    assert all(0 < len(gap) <= 400 and gap.endswith(".") for gap in answer["gaps"])


def test_the_json_is_the_contract(day):
    check(day)


def test_flow_reads_only_the_bot_flag_for_the_same_repository_and_pull_request(tmp_path, state):
    flow_kit.fill(state, tmp_path, identify=True)
    record.keep(state / "status-activity.json", {"activity": {"prs": {
        "merged_list": [{"repo": flow_kit.CORE, "number": 11, "author_is_bot": True}],
        "open_list": [{"repo": flow_kit.CORE, "number": 13, "author_is_bot": False, "author": "fixture-login"},
                      {"repo": flow_kit.CORE, "number": 18, "author_is_bot": "true"},
                      {"repo": "example-org/heinzel-plugins", "number": 12, "author_is_bot": True},
                      {"repo": "example-org/other-core", "number": 13, "author_is_bot": True}],
    }}})
    payload = run(tmp_path, "--format", "json", "flow")
    output = json.loads(payload)
    assert find(output, pr=11)["author_is_bot"] is True
    assert find(output, pr=13)["author_is_bot"] is False
    assert find(output, pr=12)["author_is_bot"] is None
    assert find(output, pr=18)["author_is_bot"] is None
    assert "fixture-login" not in payload


def test_flow_leaves_the_author_unknown_for_two_repositories_with_the_same_row_key(tmp_path, state):
    flow_kit.fill(state, tmp_path, identify=True)
    record.keep(state / "status-activity.json", {"activity": {"prs": {
        "merged_list": [{"repo": flow_kit.CORE, "number": 11, "author_is_bot": True}],
        "open_list": [{"repo": "example-org/heinzel-core", "number": 11, "author_is_bot": False},
                      {"repo": flow_kit.CORE, "number": 13, "author_is_bot": False}],
    }}})
    payload = json.loads(run(tmp_path, "--format", "json", "flow"))
    assert find(payload, pr=11)["author_is_bot"] is None
    assert find(payload, pr=13)["author_is_bot"] is False


def test_flow_leaves_the_author_unknown_for_a_configured_repository_alias(tmp_path, state):
    flow_kit.fill(state, tmp_path, identify=True)
    record.keep(state / "status-activity.json", {"activity": {"prs": {
        "repos": [{"repo": flow_kit.CORE}, {"repo": "example-org/heinzel-core"}],
        "merged_list": [{"repo": flow_kit.CORE, "number": 11, "author_is_bot": True}],
    }}})
    payload = json.loads(run(tmp_path, "--format", "json", "flow"))
    assert find(payload, pr=11)["author_is_bot"] is None


@pytest.mark.parametrize("legacy", [False, True])
def test_flow_keeps_a_foreign_card_unknown_after_its_repository_is_removed(tmp_path, state, legacy):
    from steuermaschine_heinzel.native.flow_lib import catch_up

    def pr(repo, number, title, hours, bot):
        return {"repo": repo, "number": number, "title": title, "opened_at": iso(ago(hours)), "author_is_bot": bot}

    def refresh(*rows):
        record.keep(state / "status-activity.json", {"activity": {"prs": {
            "open_list": list(rows), "repos": [{"repo": row["repo"]} for row in rows],
        }}})
        reader = catch_up.Sources(state, None, {}, NOW)
        reader.know(record.lines())
        return list(reader.opened())

    foreign = pr("example-org/heinzel-core", 42, "fix: foreign renderer", 1, False)
    [old] = refresh(foreign)
    assert old["pr_repository"] == foreign["repo"]
    if legacy:
        old.pop("pr_repository")
    record.append([old])
    # The canonical PR with that number opened before the ordinary two-day catch-up window.
    canonical = pr(flow_kit.CORE, 42, "chore: dependency updates", 72, True)
    ongoing = pr(flow_kit.CORE, 43, "chore: ongoing packages", 96, True)
    legacy_ongoing = record.line_of("review", ago(96) + 15, {
        "repo": "core", "pr": 43, "title": ongoing["title"], "branch": "chore/ongoing", "sha": "abcdef1",
    })
    older = pr(flow_kit.CORE, 44, "chore: identical title", 96, True)
    possibly_foreign = record.line_of("review", ago(96) + 3_600, {
        "repo": "core", "pr": 44, "title": older["title"], "branch": "chore/other", "sha": "abcdef2",
    })
    record.append([legacy_ongoing, possibly_foreign])
    refreshed = refresh(canonical, ongoing, older)

    before_proof = json.loads(run(tmp_path, "--format", "json", "flow"))
    assert find(before_proof, pr=42)["author_is_bot"] is None
    assert find(before_proof, pr=43)["author_is_bot"] is None

    # An identified source can backfill a previously shortened entry without duplicating its visible stop.
    new = catch_up.missing(refreshed, record.lines())
    assert {row["pr"] for row in new} == {42, 43, 44}
    record.append(new)
    assert catch_up.missing(refreshed, record.lines()) == []
    after_proof = json.loads(run(tmp_path, "--format", "json", "flow"))
    foreign_card = find(after_proof, pr=42)
    assert foreign_card["title"] == "foreign renderer" and foreign_card["author_is_bot"] is None
    live_card = find(after_proof, pr=43)
    assert live_card["author_is_bot"] is True and len(live_card["trail"]) == 1
    assert find(after_proof, pr=44)["author_is_bot"] is None
    assert all("pr_repository" not in item for item in after_proof["items"])


def test_a_malformed_activity_cache_leaves_the_author_unknown(tmp_path, state):
    flow_kit.fill(state, tmp_path, identify=True)
    record.keep(state / "status-activity.json", {"activity": []})
    result = json.loads(run(tmp_path, "--format", "json", "flow"))
    assert find(result, pr=11)["author_is_bot"] is None


def test_nothing_known_is_null_and_named_never_zero(tmp_path, state):
    answer = json.loads(run(tmp_path, "--format", "json", "flow"))
    check(answer)
    assert (answer["items"], answer["candidates"], answer["workers"], answer["slowest"]) == ([], [], [], None)
    assert all(row[name] is None for row in answer["stations"] for name in ("count", "left", "median_minutes", "oldest_minutes"))
    assert all(row["now"] is None and row["before"] is None for row in answer["measures"].values())
    assert len(answer["gaps"]) == 5 and "sm flow --backfill" in answer["gaps"][-1]


def test_without_a_copy_of_the_tracker_what_only_it_knows_is_unknown(tmp_path, state):
    flow_kit.fill(state, tmp_path)
    (state / "tracker.json").unlink()
    answer = json.loads(run(tmp_path, "--format", "json", "flow"))
    check(answer)
    counts = {row["id"]: row["count"] for row in answer["stations"]}
    assert (counts["asked"], counts["building"]) == (None, None) and all(counts[name] is not None for name in IDS[2:])
    assert "The issues could not be read: only pull requests are shown." in answer["gaps"]
    assert re.search(r"^Asked +\?$", run(tmp_path, "flow"), re.MULTILINE)


def find(answer, **want):
    [found] = [i for i in answer["items"] if all(i[name] == value for name, value in want.items())]
    return found


def test_a_change_keeps_its_name_from_the_issue_to_the_candidate_after_a_rejected_one(day):
    clock = find(day, bead="aaa11")
    assert [stop["station"] for stop in clock["trail"]] == ["asked", "building", "review", "checks", "queue", "checks", "queue", "main", "candidate", "main", "candidate"]
    assert (clock["station"], clock["version"], clock["pr"], clock["asked_by"], clock["kind"]) == ("candidate", "1.0.0rc2", 11, "owner", "bug")
    trains = {c["version"]: c for c in day["candidates"]}
    assert trains["1.0.0rc1"]["state"] == "rejected" and trains["1.0.0rc1"]["holds"] == [clock["key"]]
    assert clock["key"] in trains["1.0.0rc2"]["holds"] and find(day, pr=12)["key"] in trains["1.0.0rc2"]["holds"]
    assert (trains["1.0.0rc2"]["state"], trains["1.0.0rc2"]["published"], trains["1.0.0rc2"]["at"]) == ("accepted", iso(ago(12.4)), iso(ago(12)))
    assert (trains["1.0.0rc3"]["state"], trains["1.0.0rc3"]["published"]) == ("building", None)


def test_what_ended_without_a_merge_or_waits_for_later_is_no_change_under_way(day):
    assert not [i for i in day["items"] if i["bead"] in ("eee55", "fff66") or i["pr"] == 16]


def test_who_works_on_what_and_what_holds_it_up(day):
    quiet = find(day, bead="bbb22")
    assert (quiet["station"], quiet["worker"], quiet["stuck"]) == ("queue", "a:b1", "main's CI is red")
    workers = {w["key"]: w for w in day["workers"]}
    assert (workers["a:b1"]["state"], workers["a:b1"]["doing"], workers["a:b1"]["title"]) == ("busy", quiet["key"], "Builder")
    assert (workers["a:b2"]["state"], workers["a:b2"]["doing"], workers["a:b2"]["note"]) == ("idle", None, "on fix/other")
    assert (workers["m:one"]["places"], workers["m:one"]["state"], workers["m:two"]["state"], workers["m:two"]["note"]) == (2, "busy", "off", "asleep")
    assert (workers["vm:r-1"]["place"], workers["vm:r-1"]["doing"]) == (workers["m:one"]["place"], find(day, pr=18)["key"])
    assert find(day, bead="ccc33")["stuck"] == "no agent on this Mac works on it"
    assert find(day, bead="ddd44")["stuck"] is None and find(day, bead="ddd44")["asked_by"] == "owner"


def test_a_change_goes_on_with_the_pull_request_that_combined_it_and_with_the_releases_of_its_repository(day):
    pane = find(day, pr=14)
    assert (pane["station"], pane["version"]) == ("candidate", "1.0.0rc3")
    assert (find(day, repo="sm", pr=5)["station"], find(day, repo="sm", pr=5)["version"]) == ("released", "0.9.1")
    assert find(day, pr=2)["station"] == "main" and find(day, pr=2)["repo"] is None and find(day, pr=2)["stuck"] is None
    assert [s["station"] for s in find(day, pr=17)["trail"]] == ["building", "checks", "main"]  # an agent was seen on its branch first


def test_the_numbers_come_from_the_steps(day):
    m = day["measures"]
    assert m["reruns_per_merge"] == {"now": None, "before": None, "target": None, "unit": "per merge", "cases": None}  # nothing here counts them
    assert m["first_try_green"]["now"] == 0.6 and m["first_try_green"]["target"] == 0.9
    assert (m["bugs_open"]["now"], m["bugs_found_by_owner"]["now"]) == (2, 1)
    assert (m["agents_busy"]["now"], m["vms_busy"]["now"], m["agents_busy"]["before"]) == (1, 1, None)
    # from the begin of the work until it could be installed: 456 minutes for the clock, 90 for the map, 90 for the tool's release
    assert (m["lead_time"]["now"], m["lead_time"]["before"], m["ask_to_candidate"]["now"]) == (90, None, round((30 - 12.4) * 60))
    assert (m["lead_time"]["cases"], m["ask_to_candidate"]["cases"], m["first_try_green"]["cases"]) == (3, 1, 10)  # not the same changes
    assert sum(hour["merged"] for hour in day["hours"]) == len([i for i in day["items"] if any(s["station"] == "main" for s in i["trail"])])


def test_the_text_has_a_line_per_station_then_what_is_held_up_the_slowest_and_the_gaps(tmp_path, state):
    flow_kit.fill(state, tmp_path)
    record.append([row for pr in range(40, 45) for row in (core(pr, "review", 30), core(pr, "checks", 20), core(pr, "queue", 19.9))])
    text = run(tmp_path, "flow")
    lines = text.splitlines()
    assert [row.split("  ")[0] for row in lines[1:9]] == [picture.TITLES[name] for name in IDS]
    order = [text.index(word) for word in ("Asked", "Held up (", "Newest release candidate: 1.0.0rc3", "Slowest: ")]
    assert order == sorted(order) and "A quiet hour for all notices: main's CI is red" in text
    assert not re.search(r"heinzel-management|None|null|\bbead\b", text)


def test_a_candidate_with_no_verdict_yet_is_published_and_in_the_text_being_tested(tmp_path, state):
    record.append([line("cut", 2, repo="core", version="1.0.0rc1", tagged=ago(1.9), holds=[]), line("published", 1, repo="core", version="1.0.0rc1")])
    assert json.loads(run(tmp_path, "flow", "--format", "json"))["candidates"][0]["state"] == "published"
    assert "Newest release candidate: 1.0.0rc1, being tested since " in run(tmp_path, "flow")


def test_a_station_is_the_slowest_only_with_enough_changes_that_went_on():
    def went(prs, first, then, hours):
        return [row for pr in prs for row in (core(pr, first, 3 + hours), core(pr, then, 3))]

    few = went(range(1, picture.ENOUGH_FOR_SLOWEST), "review", "checks", 9)
    assert picture.ENOUGH_FOR_SLOWEST == 5 and draw(few).slowest is None
    enough = draw([*few, *went(range(10, 15), "checks", "queue", 1)])
    assert (enough.slowest.station, enough.slowest.share) == ("checks", 0.1)  # its share of all the usual times


# -- the rules behind it

def draw(lines, beads=(), **more):
    rows = sorted(lines, key=lambda row: row["at"])
    return picture.draw(facts.Facts(now=NOW, lines=rows, beads=list(beads), beads_at=NOW if beads else None, **more))


def trail(answer, pr):
    [item] = [i for i in answer.items if i.pr == pr]
    return [(stop.station, stop.at) for stop in item.trail]


def test_a_merge_said_twice_is_one_merge():
    answer = draw([core(1, "checks", 9), core(1, "main", 8, sha="ab" * 20, title="fix: one"), line("cut", 7.95, repo="core", version="1.0.0rc1", tagged=ago(7.9), holds=[1]),
                   core(1, "main", 7.8, sha="ab" * 6)])
    assert [name for name, _ in trail(answer, 1)] == ["checks", "main", "candidate"]
    assert answer.items[0].sha == "ab" * 20


def test_a_closed_follow_up_leaves_the_previous_delivery_and_ends_its_check_time():
    beads = [flow_kit.issue("aaa11", "A", 18, status="closed", closed_at=iso(ago(1)))]
    delivered = [
        core(1, "review", 15, bead="aaa11", branch="fix/first"),
        core(1, "checks", 14), core(1, "main", 13, sha="ab" * 20),
        line("cut", 12, repo="core", version="1.0.0rc1", holds=[1]),
        line("published", 11, repo="core", version="1.0.0rc1"),
    ]
    follow_up = [core(2, "review", 8, bead="aaa11", branch="fix/follow-up"), core(2, "checks", 7, sha="cd" * 20)]
    unrelated = [core(3, "checks", 0.5)]
    queue = [{"repo": "core", "pr": 2, "status": "queued", "added": ago(7)}]
    lines = [*delivered, *follow_up, core(2, "closed", 3), *unrelated]
    before = draw(delivered, beads)
    answer = draw(lines, beads, queue=queue, queue_at=NOW)
    assert {s.id: s.count for s in answer.stations if s.count} == {"checks": 1, "candidate": 1}
    assert {i.pr for i in answer.items} == {1, 3}
    assert next(i for i in answer.items if i.pr == 1) == before.items[0]
    assert sum(hour.merged for hour in answer.hours) == sum(hour.merged for hour in before.hours) == 1
    assert answer.candidates == before.candidates and answer.measures.lead_time == before.measures.lead_time
    historical = picture.Picture(facts.Facts(now=NOW, lines=lines, beads=beads, beads_at=NOW))
    assert historical.there([(ago(6), ago(5)), (ago(2), ago(1))])["checks"] == [1, 0]


@pytest.mark.parametrize(("closed", "active"), [(2, 1), (1, 2)])
def test_a_closed_sibling_never_sets_the_other_pull_requests_station(closed, active):
    beads = [flow_kit.issue("aaa11", "A", 18, status="in_progress")]
    lines = [
        core(1, "review", 10, bead="aaa11", branch="fix/first", sha="ab" * 20),
        core(1, "checks", 9),
        core(2, "review", 8, bead="aaa11", branch="fix/second", sha="cd" * 20),
        core(2, "checks", 7),
        core(closed, "closed", 3),
    ]
    [item] = draw(lines, beads).items
    assert (item.pr, item.station, item.since) == (active, "checks", iso(ago(9 if active == 1 else 7)))
    branch_and_sha = {1: ("fix/first", "ab" * 20), 2: ("fix/second", "cd" * 20)}
    assert (item.branch, item.sha) == branch_and_sha[active]
    reopened = draw([*lines, core(closed, "review", 2), core(closed, "checks", 1)], beads)
    assert [(i.pr, i.station, i.branch, i.sha) for i in reopened.items] == [(closed, "checks", *branch_and_sha[closed])]


def test_the_members_of_a_combined_pull_request_have_their_own_titles():
    answer = draw([core(5, "main", 8, title="fix: combine of 2 queued changes: #3, #4", members=[3, 4], titles={"3": "docs: a word"})])
    assert {(i.pr, i.title, i.kind) for i in answer.items} == {(3, "a word", "chore"), (4, "Pull request 4", None)}


@pytest.mark.parametrize(("description", "says"), [
    ("Updates arrive by themselves, tested on\nempty Macs. The owner had to press twice.\n\n## Checks\n- 12 tests", "Updates arrive by themselves, tested on empty Macs"),
    ("## What\n\n<!-- fill in\nthis -->\n![a card](card.png)\n\n- **Mail** says [who wrote](https://example.org/a), and `when`.\n- More", "Mail says who wrote, and when"),
    ("Combines #3 fix: a word\nIntegrates #4\nfeat(web): a door that opens\nBead abc12.\nCloses #7\n\nA door opens at the first press.", "A door opens at the first press"),
    ("This does two things:\n\n1. The clock goes on after sleep, in version 1.2.3 too! And more", "The clock goes on after sleep, in version 1.2.3 too!"),
    ("```\nmake everything ready\n```\n| a | table |\n> somebody said this before\n- [x] tests are written\nDone.", ""),
    ("", ""), ("Bead heinzel-management-abc12.\n", ""),
    ("Fixes the clock of a Mac that slept", "Fixes the clock of a Mac that slept"),  # a sentence, not `Fixes #7`
    ("The 2 of 3 parts are ready, and/or later more e.g. in spring", "The 2 of 3 parts are ready, and/or later more e.g. in spring"),
])
def test_what_a_change_does_is_the_first_sentence_of_its_description(description, says):
    assert words.said(description) == says


@pytest.mark.parametrize("private", ["mail mira@example.org now", "thanks to @mira for it", "see https://example.org for it", "reads ~/notes at the start", "reads /etc/hosts first", "moves src/web/app",
                                     "changes clock.py a little", "goes back to 1a2b3c4d5e at once", "asks 192.0.2.7 every minute", "ends `stop_the_clock` early", "takes `--quiet` as well", "runs with NAME=clock"])
def test_a_sentence_with_an_address_a_path_a_commit_or_code_is_left_out(private):
    assert words.said(f"The program {private}. It is faster.") == ""


def test_a_long_sentence_ends_at_a_word():
    said = words.said("The clock goes on " + "and on " * 40 + "for ever.")
    assert len(said) <= 140 and said.endswith("and on…")


def test_a_change_says_what_it_does_from_its_description_or_from_what_the_owner_wrote():
    lines = [core(1, "review", 9, title="fix: a clock", says="The clock goes on after sleep"), core(1, "checks", 8), core(2, "review", 9, title="fix: a map"),
             core(3, "review", 7, bead="own11", title="fix: tick", says="The clock ticks again"), core(3, "review", 6, bead="own11", title="fix: tick")]
    issues = [flow_kit.issue("own11", "Make the clock tick", 20, metadata={"via": "owner"}), flow_kit.issue("own22", "Make the map open in front", 20, metadata={"via": "owner"}),
              flow_kit.issue("own33", "Read ~/notes at the start", 20, metadata={"via": "owner"}), flow_kit.issue("agt44", "Tidy the clock of the map", 20)]
    answer = draw(lines, issues)
    assert {i.pr or i.bead: i.says for i in answer.items} == {1: "The clock goes on after sleep", 2: None, 3: "The clock ticks again", "own22": "Make the map open in front", "own33": None, "agt44": None}
    assert next(i.title for i in answer.items if i.pr == 3) == "Make the clock tick"


def test_a_combine_of_two_counts_as_two():
    answer = draw([core(5, "checks", 9), core(5, "main", 8, title="fix: combine of 2 queued changes: #3, #4", members=[3, 4]),
                   line("cut", 7, repo="core", version="1.0.0rc1", sha="c1" * 20, tagged=ago(6.9), holds=[5, 3, 4])])
    assert sorted(answer.candidates[0].holds) == ["p:core#3", "p:core#4"] and sum(hour.merged for hour in answer.hours) == 2
    assert {s.id: s.count for s in answer.stations if s.count} == {"candidate": 2} and next(s for s in answer.stations if s.id == "main").left == 2


def test_a_candidate_that_failed_and_is_published_after_all_is_no_longer_rejected():
    failed = [core(1, "main", 8, title="fix: one"), line("cut", 7, repo="core", version="1.0.0rc1", tagged=ago(6.9), holds=[1]), line("rejected", 6, repo="core", version="1.0.0rc1")]
    assert (draw(failed).candidates[0].state, draw(failed).items[0].station) == ("rejected", "main")
    published = draw([*failed, line("published", 5, repo="core", version="1.0.0rc1")])
    assert (published.candidates[0].state, published.candidates[0].at, published.items[0].station) == ("published", iso(ago(5)), "candidate")
    again = draw([*failed[:2], line("published", 6.5, repo="core", version="1.0.0rc1"), failed[2]])  # tried and rejected after it
    assert (again.candidates[0].state, again.items[0].station) == ("rejected", "main")


def test_a_release_without_content_is_empty_and_one_git_could_not_read_is_unknown():
    empty, unread = (line("promoted", 3, repo="core", version=version, sha="c1" * 20, **more) for version, more in (("1.0.0", {"holds": []}), ("1.0.1", {})))
    assert [gap for gap in draw([empty, unread]).gaps if "holds" in gap] == ["What 1.0.1 holds is not known yet."]


def test_a_candidate_whose_content_is_not_known_holds_nothing_and_says_so():
    answer = draw([core(1, "main", 8, title="fix: one"), line("cut", 7, repo="core", version="1.0.0rc1")])
    assert answer.candidates[0].holds == [] and "What 1.0.0rc1 holds is not known yet." in answer.gaps and answer.items[0].station == "main"


def test_an_agent_seen_first_and_an_issue_linked_later_leave_the_key_alone():
    lines = [core(1, "review", 3, branch="fix/a", title="fix: a")]
    before = draw(lines).items[0].key
    beads = [flow_kit.issue("aaa11", "A", 5, notes="merged_in: PR #1 sha=" + "ab" * 20)]
    assert before in {i.key for i in draw(lines, beads).items}


def helper(name, branch, minutes=1, **more):
    return {"id": name, "session": "s", "agent": name, "folder": f"/w/{name}", "branch": branch, "since": NOW - 7200, "seen": NOW - minutes * 60, "repo": "core"} | more


def test_a_branch_with_a_helper_on_it_is_a_change_being_built_before_anything_names_it():
    lines = [core(1, "review", 3, branch="fix/a", title="fix: a"), line("agent", 5, agent="n", branch="feat/chat-add", folder="/w/n")]
    beads = [flow_kit.issue("aaa11", "Named by its folder", 5, status="in_progress", started_at=flow_kit.iso(flow_kit.ago(4)), metadata={"worktree": "mac:/w/claimed"})]
    helpers = [helper("shipped", "fix/a"), helper("claimed", "feat/other"), helper("new", "feat/chat-add"), helper("second", "feat/chat-add"),
               helper("said", "fix/clock", subject="feat(ui): the clock is right again"), helper("paused", "ci/faster", minutes=30),
               helper("gone", "fix/long-ago", minutes=90), helper("main", "main"), helper("between", "")]
    answer = draw(lines, beads, agents=helpers)
    built = {i.key: (i.title, i.kind, i.repo, i.station, i.stuck) for i in answer.items if i.key.startswith("w:")}
    assert built == {
        "w:feat/chat-add": ("Chat add", "feature", "core", "building", None),
        "w:fix/clock": ("the clock is right again", "bug", "core", "building", None),
        "w:ci/faster": ("Faster", "chore", "core", "building", None),
    }
    assert next(i for i in answer.items if i.key == "w:feat/chat-add").since == picture.stamp(NOW - 5 * 3600)  # an agent was first seen there then
    doing = {w.key: w.doing for w in answer.workers if w.kind == "agent"}
    assert doing == {"a:shipped": "p:core#1", "a:claimed": "b:aaa11", "a:new": "w:feat/chat-add", "a:second": "w:feat/chat-add", "a:said": "w:fix/clock",
                     "a:paused": None, "a:main": None, "a:between": None}
    assert next(s for s in answer.stations if s.id == "building").count == 4


def test_a_branch_goes_on_as_its_pull_request():
    lines = [line("agent", 5, agent="n", branch="feat/chat-add", folder="/w/n"), core(7, "review", 3, branch="feat/chat-add", title="feat: add somebody to a chat")]
    answer = draw(lines, agents=[helper("n", "feat/chat-add")])
    assert [(i.key, i.title, [stop.station for stop in i.trail]) for i in answer.items] == [("p:core#7", "add somebody to a chat", ["building", "review"])]


def test_the_time_after_a_step_nobody_noted_is_not_counted_as_time_there():
    answer = draw([core(1, "review", 20), core(1, "main", 2)])
    assert next(s for s in answer.stations if s.id == "review").median_minutes is None


def test_more_changes_than_fit_are_counted():
    answer = draw([core(n, "review", 1 + n / 1000, title=f"fix: {n}") for n in range(1, 231)])
    assert len(answer.items) == 200 and answer.stations[2].count == 230 and answer.unlisted == 30 and not [gap for gap in answer.gaps if "30" in gap]


def test_a_release_is_no_change_and_a_change_that_no_release_holds_ends_on_main():
    answer = draw([core(1, "queue", 2), core(1, "main", 1, title="chore(release): v1.0.0rc1"), line("main", 200, repo="plugins", pr=3, title="ci: x", last=True),
                   line("main", 200, repo="plugins", pr=4, title="fix: y"), line("promoted", 300, repo="plugins", version="p/v1.0.0", holds=[])])
    assert [i.pr for i in answer.items] == [4]


def test_the_model_has_the_stations_in_the_order_of_the_way():
    assert list(changes.ORDER) == IDS and set(model.Measures.model_fields) == set(UNITS) and MIN == 60
