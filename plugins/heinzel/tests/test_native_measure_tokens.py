"""The token part of `sm status --releases`: weights, attribution, gaps. Every record here is invented."""

import json
from datetime import UTC, datetime

import pytest
from test_native_measure import DAYS, NOW, iso, pr, rel
from test_native_status_metrics import offline  # noqa: F401  (an autouse fixture)

from steuermaschine_heinzel.native import measure
from steuermaschine_heinzel.native.measure_lib import compute, model, token_links, token_records, tokens
from steuermaschine_heinzel.native.measure_lib.token_records import Call, Run

H, D = 3600, 86400
OPUS, SONNET, HAIKU = "claude-opus-5-6", "claude-sonnet-5-5", "claude-haiku-5-5"
SECRET = "what was said"


def call(ago=H, new=0, read=0, output=0, model=OPUS, w5=0, w1=0, fast=False):
    return Call(NOW - ago, model, new, w5, w1, read, output, fast)


def run(name="r", title="", *calls, kind="hz-builder", agent=True, finished=True, folders=()):
    return Run(name, agent, title, kind, finished, set(folders), sorted(calls, key=lambda c: c.at))


def work(million, ago=H, model=OPUS):
    """Calls worth MILLION weighted tokens, enough of them for a day that counts."""
    return [call(ago, output=int(million * 1e6 / 5 / tokens.FEW), model=model) for _ in range(tokens.FEW)]


BEADS = {"ab12c": {"title": "Fix the clock", "size": "s", "status": "closed", "closed": NOW - H}, "xy9": {"title": "Big one", "size": "l", "status": "open", "closed": None},
         "light": {"title": "A word as id", "size": "m", "status": "open", "closed": None}}
LINKS = tokens.Links(BEADS, {("heinzel", 1234): frozenset({"xy9"})})


def key(found, name):
    return next(m for m in [*found.headline, *found.measures] if m.key == name)


# -- weights ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("one", "expected"), [
    (call(new=100), 100), (call(output=100), 500), (call(read=100), 5), (call(w5=100), 125), (call(w1=100), 200), (call(new=100, model=SONNET), 50),
    (call(new=100, model="claude-opus-5-6-20261101"), 100), (call(new=100, model="claude-opus-5"), 125), (call(new=100, fast=True), 200),
    (call(new=1000, model=HAIKU), 25), (call(new=200_000, model=HAIKU), 25_000), (call(new=100, model="somebody-else-1"), 100),
])
def test_each_kind_of_token_counts_by_its_list_price(one, expected):
    assert tokens.weight(one) == pytest.approx(expected)


# -- the records ------------------------------------------------------------------------------------------------------

def record(mid, ago=H, cwd="/w/heinzel", **usage):
    return {"type": "assistant", "timestamp": iso(ago), "cwd": cwd, "message": {"id": mid, "model": OPUS, "content": SECRET, "usage": {"input_tokens": 1, "output_tokens": 2, **usage}}}


def test_a_message_counts_once_and_nothing_that_was_said_is_kept(tmp_path):
    rows = [record("m1", cache_creation_input_tokens=30, cache_creation={"ephemeral_1h_input_tokens": 10}, cache_read_input_tokens=7),
            record("m1", cache_creation_input_tokens=30), record("m2", 40 * D),
            {"type": "user", "message": {"content": '"usage"'}}, record("m3", input_tokens="many")]
    (tmp_path / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + '\n{"usage": broken')
    agents = tmp_path / "s1" / "subagents"
    agents.mkdir(parents=True)
    (agents / "agent-a1.jsonl").write_text(json.dumps(record("m1")) + "\n" + json.dumps(record("m4", cwd="/w/heinzel-ab12c")))
    (agents / "agent-a1.meta.json").write_text(json.dumps({"description": "Fix it", "agentType": "hz-builder", "finished": True}))
    (agents / "agent-a2.jsonl").write_text(json.dumps(record("m5")))
    found = {r.id: r for r in token_records.read(tmp_path, NOW - 20 * D)}
    assert set(found) == {"s1", "a1", "a2"} and not found["s1"].agent and (found["a1"].title, found["a1"].kind, found["a1"].finished) == ("Fix it", "hz-builder", True)
    assert [(c.new, c.write_5m, c.write_1h, c.read, c.output) for c in found["s1"].calls] == [(1, 20, 10, 7, 2), (0, 0, 0, 0, 2)]  # m1 once, m3 without its broken number, m2 too old
    assert len(found["a1"].calls) == 1 and found["a1"].folders == {"/w/heinzel-ab12c"} and (found["a2"].title, found["a2"].finished) == ("", False)
    assert SECRET not in repr(found)
    with pytest.raises(OSError):
        token_records.read(tmp_path / "nowhere", 0)


# -- who did what -----------------------------------------------------------------------------------------------------

def test_the_role_comes_from_the_agent_and_its_title():
    assert tokens.role(run(agent=False)) == "coordinating" == tokens.role(run(title="x", kind="hz-chore")) == tokens.role(run(title="Ship the hotfix"))
    assert [tokens.role(run(title=t)) for t in ("Review sm PR 12", "Independent delta re-review of it", "Critic 2: look", "Build the review page")] == ["reviewing"] * 3 + ["building"]
    assert tokens.role(run(title="Look around", kind="general-purpose")) == "other"


def test_an_issue_is_found_in_the_title_then_the_folder_then_by_the_pull_request():
    runs = [run("t", "Fix the clock (ab12c)"), run("f", "Fix it", folders=["/w/heinzel-xy9-dec20"]), run("p", "Review Core PR 1234"), run("n", "Make it light"),
            run("s", "Review sm 200 and heinzel 1250"),
            run("v", "Why heinzel 0.9.94 fails"), run("u", "Delta review of PR 202")]
    found = {w.run.id: (w.beads, w.pulls) for w in tokens.attribute(runs, LINKS)}
    assert found["t"][0] == {"ab12c"} and found["f"] == ({"xy9"}, {("heinzel", 1234)}) and found["p"] == ({"xy9"}, {("heinzel", 1234)})
    assert found["n"] == (set(), set())  # a word that is an id by chance; in brackets it would count
    assert found["s"][1] == {("steuermaschine", 200), ("heinzel", 1250)} and found["v"][1] == found["u"][1] == set()
    assert tokens.named("look at (light)", BEADS) == {"light"}


# -- the answer -------------------------------------------------------------------------------------------------------

def versions():
    return compute.versions([rel("v0.9.99rc2", 2 * H, 5 * H), rel("v0.9.99rc1", 10 * H, 11 * H), rel("v0.9.98", 3 * D, 3 * D, pre=False), rel("v0.9.97", 5 * D, 5 * D, pre=False)], set())


def changes():
    return compute.merges([pr(1234, 8 * H, 6 * H, 6 * H), pr(1235, 9 * H, 7 * H, 7 * H)], "CI OK")


RUNS = [run("s", "", *work(4, 6 * D), *work(3, 9 * H), *work(1, 3 * H), agent=False, kind=""), run("b", "Fix the clock (ab12c)", *work(6, 4 * H)),
        run("r", "Review Core PR 1234", *work(2, 5 * H, SONNET), kind="general-purpose"),
        run("x", "Something else", *work(8, 5 * H))]


def answer(runs=RUNS, links=LINKS, found=None, merged=None):
    return tokens.collect(runs, links, versions() if found is None else found, changes(), {"2026-12-22": 3} if merged is None else merged, DAYS, NOW)


def test_the_headlines_divide_all_work_by_what_came_out():
    found = answer()
    bead, build = found.headline
    assert (bead.value, bead.n, bead.unit) == (15.0, 1, "M tokens")  # 6 + 1 (Sonnet costs half) + 8, one closed issue; no coordination
    assert (build.value, build.n) == (4.0, 2) and "divided by 2 builds" in build.note  # 4 on the 16th, 3 and 1 today; the day of 0.9.98 has no record
    assert found.unattributed == pytest.approx(53.3, abs=0.1) and sum(found.roles.values()) == pytest.approx(100, abs=0.2) and found.approximate


def test_a_day_with_one_closed_issue_counts_in_the_week_but_has_no_bar():
    one = answer().headline[0]
    assert (one.value, one.n, one.days[-1].value, one.days[-1].n) == (15.0, 1, None, 1)
    three = answer(links=tokens.Links({f"a{n}": {"closed": NOW - H} for n in range(3)})).headline[0]
    assert three.days[-1].value == 5.0


def test_a_day_with_hardly_any_record_is_a_gap_not_cheap_work():
    thin = answer([run("s", "", call(2 * D, output=5), *work(1), agent=False)], tokens.Links({"ab12c": {**BEADS["ab12c"], "closed": NOW - 2 * D}}))
    assert key(thin, "tokens_per_bead").value is None and {d.value for d in key(thin, "tokens_per_bead").days} == {None}


def test_each_version_says_what_cutting_and_what_its_contents_cost():
    rows = {v.version: v for v in answer().versions}
    assert list(rows) == ["0.9.99rc2", "0.9.99rc1", "0.9.98"]  # newest first; 0.9.97 has no version before it
    two = rows["0.9.99rc2"]
    assert (two.cutting, two.contents, two.changes, two.changes_known) == (4.0, 1.0, 2, 1)  # #1234: the review; #1235 is named by nobody
    assert "contents at least 1 M, 2 changes" in two.line() and rows["0.9.99rc1"].contents == 0.0
    assert "0.9.99rc2" not in {v.version for v in answer(RUNS[1:2]).versions}  # the records begin after the version before


def test_contents_are_not_known_when_most_changes_are_unnamed():
    """An average of the day stood there, the same for eight versions, and looked measured."""
    unnamed = {v.version: v for v in answer([r for r in RUNS if r.id != "r"]).versions}["0.9.99rc2"]
    assert unnamed.contents is None and "contents not known, 2 changes" in unnamed.line() and unnamed.cutting == 4.0


def test_builds_candidates_and_releases_have_their_own_numbers():
    found = answer()
    assert key(found, "tokens_per_build").value == 11.5
    candidate = key(found, "tokens_per_candidate")
    assert (candidate.value, candidate.met, candidate.gap) == (None, None, "no release candidate under a plain number yet")
    release = key(found, "tokens_per_release")
    assert (release.value, release.n) == (None, 0)  # nothing is recorded between 0.9.97 and 0.9.98: no data, not 0
    more = key(answer([*RUNS, run("d", "Else", *work(2, 4 * D))]), "tokens_per_release")
    assert (more.value, more.n) == (2.0, 1) and [c.id for c in more.cases] == ["0.9.98"]
    cut = {v.version: v.cutting for v in answer().versions}
    assert cut["0.9.98"] is None and cut["0.9.99rc2"] == 4.0


def test_the_work_on_a_closed_issue_by_size():
    m = key(answer(), "tokens_bead_median")
    assert (m.value, m.n, [(c.id, c.value) for c in m.cases]) == (6.0, 1, [("size s", 6.0)]) and "1 of 1 closed issues is known" in m.note


def test_models_reviews_cache_and_what_was_lost():
    found = answer([*RUNS, run("o", "Old try", *work(1), finished=False), run("n", "New try", *work(1, 60), finished=False), run("q1", "Twice", *work(1, 5 * H)), run("q2", "Twice", *work(1, 4 * H))])
    dear = key(found, "tokens_dear_models")
    assert dear.value == pytest.approx(100 * 26 / 27, abs=0.1) and dear.cases[0].id == "building: opus-5-6" and dear.cases[-1].id == "reviewing: sonnet-5-5"
    review = key(found, "tokens_review_round")
    assert (review.value, review.n) == (1.0, 1) and "1.0 rounds per reviewed pull request" in review.note and "not recorded" in review.note
    assert key(found, "tokens_lost").n == 1  # q1; `o` made its last call an hour ago and may still run
    stopped = answer([*RUNS, run("o", "Old try", *work(1, 3 * H), finished=False)])
    assert key(stopped, "tokens_lost").n == 1
    cached = answer([run("s", "", *[call(H, new=10, read=90) for _ in range(tokens.FEW)], agent=False)])
    assert key(cached, "tokens_cached").value == 90.0 and key(cached, "tokens_cached").better == "higher"
    strange = answer([run("s", "", *work(1, H, "somebody-else-1"), agent=False)])
    assert "somebody-else-1" in key(strange, "tokens_dear_models").note


def test_the_trend_compares_two_whole_weeks_with_three_days_of_values_each():
    def trend(before, after, per_day=3):
        calls = [c for n in before for c in work(8, n * D)] + [c for n in after for c in work(2, n * D)]
        links = tokens.Links({f"a{n}{i}": {"closed": NOW - n * D} for n in (*before, *after) for i in range(per_day)})
        return answer([run("b", "x", *calls)], links).headline[0].trend

    assert trend((7, 8, 9), (1, 2, 3)) == "better"
    assert trend((), (1, 2, 3)) == trend((7, 8), (1, 2, 3)) == trend((7, 8, 9), (1, 2)) == "unknown"
    assert trend((7, 8, 9), (1, 2, 3), per_day=1) == "unknown"  # one closed issue a day: no day has a value of its own


def test_the_most_expensive_issues_of_the_week_name_the_issue_not_the_agent():
    rows = answer().beads
    assert [(b.id, b.tokens, b.building, b.reviewing) for b in rows] == [("ab12c", 6.0, 6.0, 0.0), ("xy9", 1.0, 0.0, 1.0)] and rows[0].title == "Fix the clock"
    assert "Something else" not in answer().model_dump_json()


def test_without_records_there_is_a_reason_and_no_number(tmp_path):
    none = answer([])
    assert none.gap and not none.headline and none.render() == [f"TOKENS  no data: {none.gap}"]
    assert "asks_transcripts_dir" in measure.token_use({}, tmp_path, [], [], [], [], DAYS, NOW).gap
    assert "could not be read" in measure.token_use({"asks_transcripts_dir": str(tmp_path / "gone")}, tmp_path, [], [], [], [], DAYS, NOW).gap
    blind = tokens.collect(RUNS, None, None, [], {}, DAYS, NOW)  # neither the tracker nor GitHub answered
    assert [m.value for m in blind.headline] == [None, None] and blind.versions == [] and "did not list" in key(blind, "tokens_per_release").gap
    assert model.ReleaseMeasurements(tokens=answer()).render()


def test_the_links_come_from_sms_own_records(tmp_path):
    (tmp_path / "pr-opened").mkdir()
    (tmp_path / "pr-opened/a.json").write_text(json.dumps({"repo": "o/heinzel", "pr": 1300, "branch": "fix/ab12c-clock"}))
    (tmp_path / "pr-opened/b.json").write_text("broken")
    (tmp_path / "queue.json").write_text(json.dumps({"items": [{"repo": "o/steuermaschine", "pr": "200", "bead": "x-xy9"}, {"repo": "o/heinzel", "pr": "1", "bead": ""}, 3]}))
    (tmp_path / "status-activity.json").write_text(json.dumps({"activity": {"trend": [{"date": "2026-12-22", "merged": 4}, {"date": "2026-12-21"}]}}))
    rows = [{"id": "x-ab12c", "title": "t", "labels": ["size:s", "sm"], "status": "closed", "closed_at": iso(H)}, {"id": "x-xy9", "title": "u", "status": "open", "closed_at": iso(H)}]
    found = token_links.links(rows, [{"number": 1301, "title": "fix: it (xy9)"}], tmp_path)
    assert found.pulls == {("heinzel", 1300): {"ab12c"}, ("steuermaschine", 200): {"xy9"}, ("heinzel", 1301): {"xy9"}}
    assert found.beads["ab12c"]["size"] == "s" and found.beads["ab12c"]["closed"] == pytest.approx(NOW - H, abs=1) and found.beads["xy9"]["closed"] is None
    assert token_links.merged_per_day(tmp_path) == {"2026-12-22": 4} and token_links.merged_per_day(tmp_path / "x") == {}
    assert datetime.fromtimestamp(NOW, UTC).year == 2026
