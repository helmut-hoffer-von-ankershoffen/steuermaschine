"""pzos: `sm head slots collect` drops focused registry entries of heads no open PR or local state needs; dry run by
default, apply pinned to the reviewed digest. GitHub is the fake process runner's: no variable is written."""

import json

import pytest

from steuermaschine_heinzel.native.admission_lib import focused_collect as fc

OPEN, MERGED, CLOSED, QUEUED, TREE = ("1" * 40), ("2" * 40), ("3" * 40), ("4" * 40), ("5" * 40)


def entry(head):
    return {"event": "pull_request", "head": head, "base": "b" * 40}


def values():
    return {fc.LEGACY: json.dumps({f"pull_request:{MERGED}": entry(MERGED)}),
            fc.SLOTS[0]: fc.encode_slot({f"pull_request:{OPEN}": entry(OPEN), f"pull_request:{CLOSED}": entry(CLOSED)}),
            fc.SLOTS[1]: fc.encode_slot({f"pull_request:{QUEUED}": entry(QUEUED), f"push-tree:{TREE}": {"event": "push", "tree": TREE}}),
            fc.SLOTS[2]: "", fc.SLOTS[3]: ""}


def test_merged_and_closed_heads_are_removed_open_and_referenced_kept():
    result, writes = fc.plan(values(), {OPEN}, fc.references([json.dumps({"items": [{"pr": 9, "head": QUEUED}]})]))
    assert sorted(r.key for r in result.removals) == [f"pull_request:{MERGED}", f"pull_request:{CLOSED}"]
    assert result.kept == 3 and set(writes) == {fc.LEGACY, fc.SLOTS[0]}
    assert fc.decode_slot(writes[fc.SLOTS[0]]) == {f"pull_request:{OPEN}": entry(OPEN)} and json.loads(writes[fc.LEGACY]) == {}
    assert result.sizes_after[fc.SLOTS[0]] < result.sizes_before[fc.SLOTS[0]] and result.digest


def test_unreadable_pr_state_keeps_every_entry():
    result, writes = fc.plan(values(), None, set())
    assert result.removals == [] and writes == {} and "kept" in result.note


def test_the_slot_codec_round_trips_and_is_deterministic():
    registry = {f"pull_request:{OPEN}": entry(OPEN)}
    assert fc.decode_slot(fc.encode_slot(registry)) == registry and fc.encode_slot(registry) == fc.encode_slot(dict(registry))
    with pytest.raises(fc.CollectError):
        fc.decode_slot(json.dumps({"codec": "gzip+base64", "bytes": 3, "sha256": "0" * 64, "data": "!!"}))


class Remote:
    def __init__(self, vals):
        self.vals, self.writes = dict(vals), []

    def read(self):
        return dict(self.vals)

    def write(self, name, value):
        self.writes.append(name)
        self.vals[name] = value


def test_apply_writes_only_with_the_reviewed_digest_and_reads_back():
    remote = Remote(values())
    reviewed, _ = fc.plan(remote.read(), {OPEN}, {QUEUED})
    with pytest.raises(fc.CollectError, match="changed since the review"):
        fc.apply(remote.read, remote.write, lambda: {OPEN}, lambda: {QUEUED}, "0" * 64)
    assert remote.writes == []
    done = fc.apply(remote.read, remote.write, lambda: {OPEN}, lambda: {QUEUED}, reviewed.digest)
    assert done.applied and remote.writes == [fc.LEGACY, fc.SLOTS[0]]
    again, writes = fc.plan(remote.read(), {OPEN}, {QUEUED})
    assert again.removals == [] and writes == {}


def test_a_head_that_opened_after_the_review_refuses_the_apply():
    remote = Remote(values())
    reviewed, _ = fc.plan(remote.read(), {OPEN}, set())
    with pytest.raises(fc.CollectError):
        fc.apply(remote.read, remote.write, lambda: {OPEN, CLOSED}, lambda: set(), reviewed.digest)
    assert remote.writes == []


def test_a_readback_mismatch_is_reported():
    remote = Remote(values())
    reviewed, _ = fc.plan(remote.read(), {OPEN}, set())

    def lossy(name, value):
        remote.vals[name] = value + " "

    with pytest.raises(fc.CollectError, match="readback differs"):
        fc.apply(remote.read, lossy, lambda: {OPEN}, lambda: set(), reviewed.digest)


def test_the_command_dry_run_reads_and_writes_nothing(tmp_path, monkeypatch):
    from coord_kit import app_runtime

    from steuermaschine.protocols import Result
    from steuermaschine.testing import FakeCommands, invoke

    c = FakeCommands()
    c.on(["gh", "api"], Result(0, json.dumps({"variables": [{"name": n, "value": v} for n, v in values().items()]}), ""))
    c.on(["gh", "pr", "list"], Result(0, json.dumps([{"headRefOid": OPEN}, {"headRefOid": QUEUED}]), ""))
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(tmp_path / "state"))
    out = invoke(app_runtime(tmp_path, c), ["head", "slots", "collect"])
    assert out.exit_code == 0, out.stderr
    assert "2 would remove, 3 kept" in out.stdout and "--apply --expected-sha256" in out.stdout
    assert not any(call[:3] == ["gh", "variable", "set"] for call in c.calls)
    refused = invoke(app_runtime(tmp_path, c), ["head", "slots", "collect", "--apply", "--expected-sha256", "0" * 64])
    assert refused.exit_code != 0 and "no verdict" in refused.stderr
    assert not any(call[:3] == ["gh", "variable", "set"] for call in c.calls)


def _io(tmp_path, monkeypatch, c):
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine.testing import fake_providers
    from steuermaschine_heinzel.native import admission

    monkeypatch.setenv("STEUERMASCHINE_HOME", str(tmp_path / "state"))
    with using(NativeRuntime(fake_providers(commands=c), {}, None)):
        return admission._slot_io()


def test_the_slot_io_reads_writes_and_refuses_what_it_cannot_read(tmp_path, monkeypatch):
    from steuermaschine.protocols import Result
    from steuermaschine.testing import FakeCommands

    c = FakeCommands()
    c.on(["gh", "api"], Result(1, "", "HTTP 502"))
    c.on(["gh", "variable", "set"], Result(1, "", "forbidden"))
    c.on(["gh", "pr", "list"], Result(0, json.dumps([{"headRefOid": OPEN}] * 300), ""))
    read, write, open_heads, referenced = _io(tmp_path, monkeypatch, c)
    with pytest.raises(fc.CollectError, match="cannot read the variables"):
        read()
    with pytest.raises(fc.CollectError, match="writing X failed: forbidden"):
        write("X", "v")
    assert open_heads() is None  # possibly truncated: everything is kept
    c.on(["gh", "pr", "list"], Result(0, json.dumps([{"headRefOid": OPEN}]), ""))
    assert open_heads() == {OPEN}
    from steuermaschine_heinzel import state as statedir

    state = statedir.root()
    (state / "train").mkdir(parents=True, exist_ok=True)
    (state / "train" / "v1.json").write_text(json.dumps({"head": QUEUED}))
    (state / "queue.json").write_text(json.dumps({"items": [{"head": MERGED}]}))
    assert {QUEUED, MERGED} <= referenced()


def test_the_command_apply_needs_the_reviewed_digest_and_an_unreadable_world_refuses(tmp_path, monkeypatch):
    from coord_kit import app_runtime

    from steuermaschine.protocols import Result
    from steuermaschine.testing import FakeCommands, invoke

    c = FakeCommands()
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(tmp_path / "state"))
    usage = invoke(app_runtime(tmp_path, c), ["head", "slots", "collect", "--apply"])
    assert usage.exit_code == 2 and "--apply needs --expected-sha256" in usage.stderr
    c.on(["gh", "api"], Result(1, "", "HTTP 502"))
    down = invoke(app_runtime(tmp_path, c), ["head", "slots", "collect"])
    assert down.exit_code == 1 and "slots collect: cannot read the variables" in down.stderr


def test_the_slot_io_collects_nothing_while_state_is_unmigrated_or_unreadable(tmp_path, monkeypatch):
    from steuermaschine.statemove import MigrationError
    from steuermaschine.testing import FakeCommands
    from steuermaschine_heinzel import state as statedir

    *_, referenced = _io(tmp_path, monkeypatch, FakeCommands())
    real = statedir.path
    queue = statedir.root() / "queue.json"
    queue.write_text("{}")
    queue.chmod(0)
    try:
        with pytest.raises(fc.CollectError, match="cannot read"):
            referenced()
    finally:
        queue.chmod(0o600)

    def unmigrated(name, under=None):
        raise MigrationError("old path")

    monkeypatch.setattr(statedir, "path", unmigrated)
    with pytest.raises(fc.CollectError, match="is not at its new path"):
        referenced()
    monkeypatch.setattr(statedir, "path", real)


@pytest.mark.parametrize(("change", "why"), [
    (lambda v: v | {fc.LEGACY: "{not json"}, "undecodable"),
    (lambda v: v | {fc.LEGACY: "[]"}, "is not an object"),
    (lambda v: v | {fc.SLOTS[0]: json.dumps({"codec": "zip"})}, "invalid focused slot envelope"),
    (lambda v: v | {fc.SLOTS[0]: "{bad"}, "undecodable focused slot"),
    (lambda v: v | {fc.SLOTS[0]: json.dumps({**json.loads(v[fc.SLOTS[0]]), "sha256": "0" * 64})}, "length or digest mismatch"),
])
def test_a_corrupt_registry_refuses_before_anything_is_planned(change, why):
    with pytest.raises(fc.CollectError, match=why):
        fc.plan(change(values()), {OPEN}, set())


def test_a_slot_that_is_not_an_object_refuses():
    raw = json.dumps([1]).encode()
    import base64
    import gzip
    import hashlib

    envelope = {"schema": 1, "codec": "gzip+base64", "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                "data": base64.b64encode(gzip.compress(raw, mtime=0)).decode()}
    with pytest.raises(fc.CollectError, match="not an object"):
        fc.decode_slot(json.dumps(envelope))
    assert fc.encode_slot({}) == ""


def test_unreadable_open_prs_keep_everything_and_refuse_the_apply():
    result, writes = fc.plan(values(), None, set())
    assert writes == {} and result.render() == [result.note] and "every entry is kept" in result.note
    with pytest.raises(fc.CollectError, match="every entry is kept"):
        fc.apply(lambda: values(), lambda *a: pytest.fail("nothing is written"), lambda: None, lambda: set(), "0" * 64)


def test_a_plan_that_would_overfill_a_variable_refuses(monkeypatch):
    monkeypatch.setattr(fc, "MAX_VAR", 10)
    with pytest.raises(fc.CollectError, match="would exceed 10 bytes"):
        fc.plan(values(), {OPEN}, set())
