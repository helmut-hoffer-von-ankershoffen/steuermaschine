"""One synchronized round for a list of closures. All tracker effects are fake."""

import json

import pytest
from coord_kit import app_runtime, ok
from test_native_tracker_sync import fail, sequence, verbs, world

from steuermaschine.testing import invoke

ITEMS = [{"bead": "abc", "evidence": "verified on device"}, {"bead": "def", "evidence": "fixed in build 9"}]


def tracker():
    c = world()
    c.on(["bd", "show"], lambda argv: ok([{"id": argv[2], "title": "Label", "status": "open", "labels": ["phase:idea"], "metadata": {"worktree": "a"}}]))
    return c


def run(tmp_path, c, data=ITEMS, *args):
    path = tmp_path / "evidence.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return invoke(app_runtime(tmp_path, c), ["work", "done-batch", str(path), *args])


def test_batch_reads_only_by_default_then_writes_and_renews_the_export_once(tmp_path):
    c = tracker()
    preview = run(tmp_path, c)
    assert preview.exit_code == 0, preview.stderr
    assert "would close" in preview.stdout and "Label" in preview.stdout and "fixed in build 9" in preview.stdout
    assert verbs(c) == ["show", "show"]
    c = tracker()
    result = run(tmp_path, c, ITEMS, "--apply", "--format", "json")
    assert result.exit_code == 0, result.stderr
    rows = json.loads(result.stdout)["rows"]
    assert [row["action"] for row in rows] == ["closed", "closed"]
    assert [row["evidence"] for row in rows] == [i["evidence"] for i in ITEMS]
    seq = verbs(c)
    assert "pull" not in seq and "push" not in seq  # the tick syncs
    assert seq.count("export") == 1 and seq.index("show") < seq.index("close") < seq.index("export")
    assert seq[seq.index("show"):seq.index("update")].count("show") >= 2
    for item in ITEMS:
        full = "heinzel-management-" + item["bead"]
        assert ["bd", "update", full, "--remove-label", "phase:idea", "--unset-metadata", "worktree"] in c.calls
        assert ["bd", "close", full, "--force", "--reason", item["evidence"]] in c.calls


@pytest.mark.parametrize("data", [
    "invalid", "[]", "{}", '[{"bead":"abc","bead":"def","evidence":"ok"}]',
    [None], [{"bead": 123, "evidence": "proof"}], [{"bead": "abc", "note": "reason"}],
    [*ITEMS, {"bead": "heinzel-management-abc", "evidence": "duplicate"}],
    [*ITEMS, {"bead": "zzz", "evidence": " "}], [{"bead": "abc", "evidence": 1}],
    [{"bead": "abc", "evidence": "bad" + chr(0)}], [{"bead": "--all", "evidence": "bad"}],
])
def test_bad_input_never_touches_tracker(tmp_path, data):
    c = tracker()
    assert run(tmp_path, c, data, "--apply").exit_code == 2
    assert not c.calls


@pytest.mark.parametrize("record", [
    [], [{"id": "heinzel-management-defxyz", "status": "open"}],
    [{"id": "heinzel-management-def", "status": "open"}, False],
    {"id": "heinzel-management-def", "status": "closed", "close_reason": "different"},
    {"id": "heinzel-management-def", "status": "blocked"},
])
def test_invalid_last_item_prevents_all_issue_writes(tmp_path, record):
    c = tracker()
    c.on(["bd", "show", "heinzel-management-def"], ok(record))
    result = run(tmp_path, c, ITEMS, "--apply")
    assert result.exit_code != 0
    assert "close" not in verbs(c) and "update" not in verbs(c)


def test_partial_failure_names_completed_id_and_retry_skips_it(tmp_path):
    c = tracker()
    c.on(["bd", "close", "heinzel-management-def"], fail("write failure"))
    result = run(tmp_path, c, ITEMS, "--apply")
    assert result.exit_code == 1
    assert "heinzel-management-abc" in result.stderr and "write failure" in result.stderr
    assert not any(cmd[:3] == ["bd", "update", "heinzel-management-def"] for cmd in c.calls)
    c = tracker()
    c.on(["bd", "show", "heinzel-management-abc"], ok({"id": "heinzel-management-abc", "status": "closed", "close_reason": "verified on device"}))
    retried = run(tmp_path, c, ITEMS, "--apply")
    assert retried.exit_code == 0 and "already closed" in retried.stdout
    assert verbs(c).count("close") == 1
    assert not any(cmd[1] in ("close", "update") and cmd[2].endswith("-abc") for cmd in c.calls)


def test_changed_record_is_rejected_at_write_time(tmp_path):
    c = tracker()
    row = {"id": "heinzel-management-abc", "status": "open"}
    c.on(["bd", "show", row["id"]], sequence(ok(row), ok({**row, "status": "closed", "close_reason": "different"})))
    result = run(tmp_path, c, ITEMS, "--apply")
    assert result.exit_code == 1 and "changed after the batch check" in result.stderr
    assert "update" not in verbs(c) and "close" not in verbs(c)


def test_close_succeeds_cleanup_fails_and_a_retry_only_cleans(tmp_path):
    c = tracker()
    full = "heinzel-management-abc"
    c.on(["bd", "update", full], fail("cleanup failed"))
    result = run(tmp_path, c, ITEMS, "--apply")
    assert result.exit_code == 1 and f"Closed in this run: {full}" in result.stderr
    assert verbs(c).index("close") < verbs(c).index("update")
    c = tracker()
    c.on(["bd", "show", full], ok({"id": full, "status": "closed", "close_reason": ITEMS[0]["evidence"],
                                  "labels": ["phase:idea"], "metadata": {"worktree": "a"}}))
    result = run(tmp_path, c, ITEMS, "--apply")
    assert result.exit_code == 0 and f"cleaned {full}" in result.stdout
    assert not any(cmd[:3] == ["bd", "close", full] for cmd in c.calls)
    assert ["bd", "update", full, "--remove-label", "phase:idea", "--unset-metadata", "worktree"] in c.calls


@pytest.mark.parametrize("configured", [True, False])
def test_local_only_writers_and_batches_share_one_lock(tmp_path, configured):
    from steuermaschine_heinzel.native.tasks_lib import sync

    c = world(remotes="")
    rt = app_runtime(tmp_path, c, coord_tracker_sync=configured)
    rt.providers.store.held.add(sync.LOCK_NAME)
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps(ITEMS))
    for args in (["work", "done-batch", str(path), "--apply"], ["work", "done", "abc", "proof"]):
        result = invoke(rt, args)
        assert result.exit_code == 75
        assert not {"show", "update", "close", "push", "pull"} & set(verbs(c))
    rt.providers.store.held.clear()
    c.on(["bd", "show"], lambda argv: ok([{"id": argv[2], "status": "open"}]))
    assert invoke(rt, ["work", "done-batch", str(path), "--apply"]).exit_code == 0
    assert verbs(c).count("close") == 2 and not {"push", "pull"} & set(verbs(c))
