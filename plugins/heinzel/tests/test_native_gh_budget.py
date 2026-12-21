"""gh_budget: the shared GitHub rate-limit backoff (per resource, validated, alarmed) and the hzlib.gh gate."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import gh_budget, hzlib

NOW = 1_000_000.0


def write(blocks):
    gh_budget.LIMIT_FILE.write_text(json.dumps({"blocks": blocks}))


def test_a_primary_limit_needs_remaining_zero_and_blocks_only_its_resource(gh_alarms):
    head = f"X-Ratelimit-Remaining: 0\nX-Ratelimit-Reset: {int(NOW) + 300}\nX-Ratelimit-Resource: graphql"
    assert gh_budget.record(head, "core", now=NOW) == 300
    assert gh_budget.blocked_for("graphql", now=NOW) == 300 and gh_budget.blocked_for("core", now=NOW) == 0
    assert ("raise", gh_budget.ALARM_KEY) in gh_alarms


def test_a_secondary_limit_uses_retry_after_not_the_hourly_reset_and_holds_all(gh_alarms):
    text = f"Retry-After: 60\nX-Ratelimit-Remaining: 4000\nX-Ratelimit-Reset: {int(NOW) + 3000}"
    assert gh_budget.record(text, "core", now=NOW) == 60
    assert gh_budget.blocked_for("core", now=NOW) == 60 == gh_budget.blocked_for("graphql", now=NOW)
    assert gh_budget.blocked_for("core", now=NOW + 61) == 0 and ("clear", gh_budget.ALARM_KEY) in gh_alarms
    assert not gh_budget.LIMIT_FILE.exists()


def test_a_reset_with_budget_left_is_ignored_and_the_floor_applies(monkeypatch):
    monkeypatch.setattr(gh_budget, "reset_lookup", lambda _r: None)
    assert gh_budget.record(f"X-Ratelimit-Remaining: 7\nX-Ratelimit-Reset: {int(NOW) + 3000}", now=NOW) == gh_budget.FLOOR


def test_a_reset_in_the_past_or_over_the_cap_is_bounded(monkeypatch):
    monkeypatch.setattr(gh_budget, "reset_lookup", lambda _r: None)
    assert gh_budget.record(f"X-Ratelimit-Remaining: 0\nX-Ratelimit-Reset: {int(NOW) - 5}", now=NOW) == gh_budget.FLOOR  # clock ahead
    assert gh_budget.record(f"X-Ratelimit-Remaining: 0\nX-Ratelimit-Reset: {int(NOW) + 99999}", "graphql", now=NOW) == gh_budget.CAP


def test_the_free_lookup_is_used_without_headers_and_its_failure_means_the_floor(monkeypatch):
    monkeypatch.setattr(gh_budget, "reset_lookup", lambda _r: int(NOW) + 200)
    assert gh_budget.record("gh: API rate limit exceeded", now=NOW) == 200

    def boom(_r):
        raise TimeoutError("20 s")

    monkeypatch.setattr(gh_budget, "reset_lookup", boom)
    gh_budget.LIMIT_FILE.unlink()
    assert gh_budget.record("gh: API rate limit exceeded", now=NOW) == gh_budget.FLOOR


def test_the_later_time_wins_and_the_file_is_replaced_whole():
    gh_budget.record("Retry-After: 500", now=NOW)
    gh_budget.record("Retry-After: 60", now=NOW)
    assert gh_budget.blocked_for("core", now=NOW) == 500
    assert not list(gh_budget.LIMIT_FILE.parent.glob("gh-limit.json.*"))  # no half-written leftover


@pytest.mark.parametrize("content", [
    '{"until": 9999999999}', '{"blocks": {"core": 9999999999}}', '{"blocks": {"core": 1e400}}', '{"blocks": {"core": null}}',
    '{"blocks": {"core": [1]}}', '{"blocks": {"core": NaN}}', '{"blocks": {"core": "1e12"}}', '{"blocks": {"core": true}}',
    '{"blocks": 3}', "garbage", "[]",
])
def test_a_damaged_or_implausible_file_is_ignored_removed_and_alarmed(content, gh_alarms):
    gh_budget.LIMIT_FILE.write_text(content)
    assert gh_budget.blocked_for("core") == 0
    assert not gh_budget.LIMIT_FILE.exists() and ("raise", gh_budget.ALARM_KEY) in gh_alarms


def test_an_unwritable_file_still_answers(monkeypatch):
    monkeypatch.setattr(gh_budget, "LIMIT_FILE", gh_budget.LIMIT_FILE.parent / "f" / "x" / "gh-limit.json")
    monkeypatch.setattr(gh_budget.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("full")))
    assert gh_budget.record("Retry-After: 5", now=NOW) == 5


def test_counter_names_the_caller_and_resources_are_told_apart():
    gh_budget.count()
    assert gh_budget.summary().startswith("gh calls 1: test_native_gh_budget.test_counter")
    assert gh_budget.resource_of(("pr", "view", "1")) == "graphql" == gh_budget.resource_of(("api", "graphql", "-f", "q=x"))
    assert gh_budget.resource_of(("api", "repos/x/y")) == "core" == gh_budget.resource_of(("run", "list"))
    assert gh_budget.is_rate_limit("gh: API rate limit exceeded") and not gh_budget.is_rate_limit("could not find secondary branch")


def test_hzlib_holds_reads_but_never_a_safety_action(monkeypatch, capsys):
    now = time.time()
    write({"core": now + 300})
    monkeypatch.setattr(hzlib, "_gh_process", lambda *a, **k: pytest.fail("a held read must not call gh"))
    assert hzlib.gh("api", "repos/x/y") == (hzlib.GH_RATE_LIMITED, "") and "retry after" in capsys.readouterr().err
    ran = []
    monkeypatch.setattr(hzlib, "_gh_process", lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0, stdout="ok", stderr=""))
    for args in (("pr", "merge", "5", "--disable-auto"), ("run", "cancel", "9"), ("pr", "close", "5")):
        assert hzlib.gh(*args) == (0, "ok")
    assert len(ran) == 3


def test_hzlib_graphql_is_not_held_by_a_core_block_and_a_refusal_is_recorded(monkeypatch, capsys):
    write({"core": time.time() + 300})
    monkeypatch.setattr(hzlib, "_gh_process", lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="gh: API rate limit exceeded"))
    monkeypatch.setattr(gh_budget, "reset_lookup", lambda _r: None)
    assert hzlib.gh("pr", "view", "1") == (hzlib.GH_RATE_LIMITED, "")
    assert json.loads(gh_budget.LIMIT_FILE.read_text())["blocks"]["graphql"] > time.time()
    assert "retry after" in capsys.readouterr().err


def test_a_fresh_hzlib_copy_leaves_the_real_lookup_bound(monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import edge

    monkeypatch.setattr(gh_budget, "reset_lookup", hzlib._reset_of)  # put back even if the copy rebinds it
    copy = edge.fresh(hzlib.__name__)
    assert copy._reset_of is not hzlib._reset_of and gh_budget.reset_lookup is hzlib._reset_of


def test_hzlib_binds_the_free_lookup_for_the_named_resource(monkeypatch):
    assert gh_budget.reset_lookup is hzlib._reset_of
    seen = []
    monkeypatch.setattr(hzlib, "_gh_process", lambda *a, **k: seen.append(a) or SimpleNamespace(returncode=0, stdout="1797861246\n"))
    assert hzlib._reset_of("graphql") == 1797861246 and ".resources.graphql" in seen[0][3]
    monkeypatch.setattr(hzlib, "_gh_process", lambda *a, **k: SimpleNamespace(returncode=0, stdout="\n"))
    assert hzlib._reset_of("core") is None  # budget left: no reset to wait for
    monkeypatch.setattr(hzlib, "_gh_process", lambda *a, **k: SimpleNamespace(returncode=1, stdout=""))
    assert hzlib._reset_of("core") is None
