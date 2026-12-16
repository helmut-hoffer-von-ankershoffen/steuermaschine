"""The release runner takes a release candidate X.Y.ZrcN on the existing path (bead 9z155): PEP 440 order, the exact
version handed to release.sh, the rc app and release stay pre-releases, never promoted or Latest; finals unchanged."""

import pytest
from steuermaschine_heinzel import state as statedir


@pytest.fixture
def rel(tool, home, monkeypatch):
    module = tool("hz-release")
    assert module.paths()[1] == statedir.root() / "release.json"  # isolated receipt before any write
    monkeypatch.setattr(module.hzlib, "say", lambda *_: None)
    monkeypatch.setattr(module.hzlib, "sleep", lambda *_: None)
    return module


def test_vkey_orders_by_pep_440_and_never_crashes_on_an_rc(rel):
    order = ["0.9.98", "0.9.99rc1", "0.9.99rc2", "0.9.99rc10", "0.9.99", "0.9.100rc1", "0.9.100", "0.10.0rc1", "0.10.0", "1.0.0"]
    assert sorted(reversed(order), key=rel.vkey) == order


@pytest.mark.parametrize("finals", [["1.2.10", "1.2.9", "1.10.0", "1.9.99", "0.9.100", "2.0.0", "1.2.3"]])
def test_vkey_orders_finals_exactly_as_the_integer_parts_did(rel, finals):
    assert sorted(finals, key=rel.vkey) == sorted(finals, key=lambda v: tuple(int(p) for p in v.split(".")))


def test_exact_version_takes_one_rc_spelling_and_final_keeps_its_pattern(rel):
    for good in ("0.9.99", "0.9.99rc1", "0.9.99rc12"):
        assert rel.EXACT_VERSION.fullmatch(good)
    for bad in ("0.9.99rc0", "0.9.99RC1", "0.9.99rc01", "0.9rc1", "1.0rc", "0.9.99.dev1", "0.9.99-rc1", "0.9.99rc"):
        assert not rel.EXACT_VERSION.fullmatch(bad)
    assert rel.FINAL_VERSION.pattern == r"[0-9]+\.[0-9]+\.[0-9]+"


def test_an_rc_of_the_next_patch_or_minor_is_cut_with_its_exact_version(rel, monkeypatch):
    monkeypatch.setattr(rel, "newest_core_tag", lambda: (0, "v0.9.98"))
    assert rel.next_version("0.9.99rc1") == ("0.9.99rc1", "0.9.99rc1")
    assert rel.next_version("0.10.0rc3") == ("0.10.0rc3", "0.10.0rc3")
    for wrong in ("0.9.98rc1", "0.9.100rc1", "1.0.0rc1", "0.11.0rc1"):
        with pytest.raises(rel.Stop, match="no release candidate of the next patch or minor after 0.9.98"):
            rel.next_version(wrong)


def test_finals_keep_their_bump_kind_while_rc_tags_exist(rel, monkeypatch):
    """The newest core tag stays the newest FINAL tag: rc tags never move `patch` or the bump kind of a final."""
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: (0, "v0.9.99rc2\nv0.9.99rc1\nv0.9.98\nv0.9.97\n"))
    assert rel.newest_core_tag() == (0, "v0.9.98")
    assert rel.next_version("patch") == ("0.9.99", "patch")
    assert rel.next_version("0.9.99") == ("0.9.99", "patch")
    assert rel.next_version("0.10.0") == ("0.10.0", "minor")
    assert rel.next_version("1.0.0") == ("1.0.0", "major")


def test_patch_resumes_an_unfinished_rc_with_its_exact_version(rel, monkeypatch):
    monkeypatch.setattr(rel, "newest_core_tag", lambda: (0, "v0.9.98"))
    rel.write_state({"version": "0.9.99rc1"})
    assert rel.next_version("patch") == ("0.9.99rc1", "0.9.99rc1")
    rel.write_state({"version": "0.9.99"})
    assert rel.next_version("patch") == ("0.9.99", "patch")


def test_an_absorbed_unpublished_rc_never_uses_up_its_final(rel, monkeypatch):
    monkeypatch.setattr(rel, "tail_receipts", lambda: [("0.9.99rc1", {"never_published": True, "absorbed_by": "0.9.99"}),
                                                       ("0.9.99", {"never_published": True, "absorbed_by": "0.9.100"})])
    assert rel.used_through((0, 9, 98)) == (0, 9, 99)
    monkeypatch.setattr(rel, "tail_receipts", lambda: [("0.9.99rc1", {"never_published": True, "absorbed_by": "0.9.99"})])
    assert rel.used_through((0, 9, 98)) == (0, 9, 98)


def test_tail_receipts_of_rc_and_final_sort_by_pep_440(rel):
    rel.tail_dir().mkdir(parents=True, exist_ok=True)
    for version in ("0.9.99", "0.9.99rc2", "0.9.98", "0.9.99rc1"):
        rel.tail_receipt(version).write_text(f'{{"version": "{version}"}}')
    (rel.tail_dir() / "v0.9.99rc0.json").write_text("{}")  # malformed: never a receipt
    assert [v for v, _ in rel.tail_receipts()] == ["0.9.98", "0.9.99rc1", "0.9.99rc2", "0.9.99"]


def test_an_absorbed_rc_is_absorbed_by_its_final_and_a_final_as_before(rel, monkeypatch):
    monkeypatch.setattr(rel.hzlib, "ghj", lambda *a, **k: [])
    monkeypatch.setattr(rel, "newest_core_tag", lambda: (0, "v0.9.98"))
    assert rel.absorber_version("0.9.99rc1") == "0.9.99"
    assert rel.absorber_version("0.9.98") == "0.9.99"


def promote_world(rel, monkeypatch, release):
    rel.write_state({"version": "0.9.99rc1"})
    calls = []

    def gh(*args):
        calls.append(args)
        return 0, ""

    monkeypatch.setattr(rel.hzlib, "gh", gh)
    monkeypatch.setattr(rel.hzlib, "ghj", lambda *a, **k: release)
    return calls


def test_an_accepted_rc_stays_a_pre_release_and_never_becomes_latest(rel, monkeypatch):
    calls = promote_world(rel, monkeypatch, {"tag_name": "v0.9.99rc1", "draft": False, "prerelease": True})
    rel.real_promote_release("0.9.99rc1")
    assert calls == [] and "promoted_at" not in rel.state()


def test_an_rc_published_as_final_stops_and_is_never_edited(rel, monkeypatch):
    calls = promote_world(rel, monkeypatch, {"tag_name": "v0.9.99rc1", "draft": False, "prerelease": False})
    with pytest.raises(rel.Stop, match="release candidate but not a pre-release"):
        rel.real_promote_release("0.9.99rc1")
    assert calls == []


def compose_world(rel, monkeypatch, version, apps):
    rel.write_state({"version": version})
    seen = {"dispatch": [], "apps": list(apps)}
    monkeypatch.setattr(rel, "compose_busy", lambda: False)

    def published(repo, tag):
        if repo == rel.CORE:
            return {"tag_name": tag, "draft": False, "prerelease": True}
        app = seen["apps"].pop(0) if len(seen["apps"]) > 1 else seen["apps"][0]
        return None if app is None else {"tag_name": tag, "draft": False, "prerelease": app == "held"}

    def dispatch(repo, workflow, ref, key, **inputs):
        seen["dispatch"].append(key)
        rel.remember(**{key: "2026-01-01T00:00:00Z"})

    done = {"databaseId": 7, "status": "completed", "conclusion": "success"}
    monkeypatch.setattr(rel, "published_release", published)
    monkeypatch.setattr(rel, "ours", lambda *a: done if seen["dispatch"] else None)
    monkeypatch.setattr(rel, "dispatch", dispatch)
    return seen


def test_an_rc_app_is_done_as_a_pre_release_and_never_finalized(rel, monkeypatch):
    seen = compose_world(rel, monkeypatch, "1.2.4rc1", [None, None, "held"])
    rel.compose_step("1.2.4rc1", 60)
    assert seen["dispatch"] == ["compose"]


def test_a_final_app_never_satisfies_an_rc(rel, monkeypatch):
    compose_world(rel, monkeypatch, "1.2.4rc1", ["final"])
    rel.remember(compose="2026-01-01T00:00:00Z")
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(rel.time, "time", lambda: next(clock))
    with pytest.raises(rel.Stop, match="timed out"):
        rel.compose_step("1.2.4rc1", 30)


def test_the_release_script_gets_the_exact_rc_version(rel, monkeypatch):
    seen = []
    monkeypatch.setattr(rel.edge, "gate", lambda: ["gate"])
    monkeypatch.setattr(rel.edge, "run", lambda argv, **kw: seen.append(argv))
    rel.run_release_script("/w", "0.9.99rc1", "intro")
    rel.run_release_script("/w", "patch", "intro")
    assert seen == [["gate", "bash", "scripts/release.sh", "0.9.99rc1"], ["gate", "bash", "scripts/release.sh", "patch"]]
