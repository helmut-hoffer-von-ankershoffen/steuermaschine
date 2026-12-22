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
    monkeypatch.setattr(rel.wire, "gate", lambda: ["gate"])
    monkeypatch.setattr(rel.wire, "run", lambda argv, **kw: seen.append(argv))
    rel.run_release_script("/w", "0.9.99rc1", "intro")
    rel.run_release_script("/w", "patch", "intro")
    assert seen == [["gate", "bash", "scripts/release.sh", "0.9.99rc1"], ["gate", "bash", "scripts/release.sh", "patch"]]


# ----------------------------------------------------------------------------- main reads X.Y.ZrcN after an rc merged
def lock_files(old, new):
    lock = 'version = 1\n\n[[package]]\nname = "heinzel"\nversion = "{}"\n\n[[package]]\nname = "croniter"\nversion = "2.0.0"\n'
    project = '[project]\nname = "heinzel"\nversion = "{0}"\n\n[tool.bumpversion]\ncurrent_version = "{0}"\n'
    return {"base:uv.lock": lock.format(old), "head:uv.lock": lock.format(new),
            "base:pyproject.toml": project.format(old), "head:pyproject.toml": project.format(new)}


def generated_files(old, new, copier_old, copier_new):
    plugin = '{{"name":"heinzel","version":"{}","description":"cli"}}\n'
    copier = 'heinzel_version:\n  type: str\n  default: "{}" # bumped by the release process\n  when: false\n'
    acceptance = 'FOREGROUND_UI = {{\n    "{}": ("ui", "serve"),\n}}\n'
    return {"base:agent-skills/.claude-plugin/plugin.json": plugin.format(old), "head:agent-skills/.claude-plugin/plugin.json": plugin.format(new),
            "base:copier.yml": copier.format(copier_old), "head:copier.yml": copier.format(copier_new),
            "base:scripts/acceptance/run_acceptance.py": acceptance.format(old),
            "head:scripts/acceptance/run_acceptance.py": acceptance.format(old)[:-2] + f'    "{new}": ("ui", "serve"),\n}}\n'}


# (old main version, new version, copier default before, copier default after): an rc leaves the template default at
# the last final, the final after an rc bumps it from there.
CHAIN = [("0.9.98", "0.9.99rc1", "0.9.98", "0.9.98"), ("0.9.99rc1", "0.9.99rc2", "0.9.98", "0.9.98"),
         ("0.9.99rc2", "0.9.99", "0.9.98", "0.9.99"), ("0.9.98", "0.9.99", "0.9.98", "0.9.99")]


@pytest.mark.parametrize(("old", "new", "copier_old", "copier_new"), CHAIN)
def test_rc1_then_rc2_then_the_final_pass_the_release_pr_scope(rel, monkeypatch, tmp_path, old, new, copier_old, copier_new):
    files = lock_files(old, new) | generated_files(old, new, copier_old, copier_new)
    monkeypatch.setattr(rel, "_git_show_text", lambda _work, spec: files[spec])
    assert rel._verify_release_lock(str(tmp_path), "base", "head", new) == old
    rel._verify_release_generated_files(str(tmp_path), "base", "head", old, new)


@pytest.mark.parametrize(("old", "new", "copier_old", "copier_new"), [
    ("0.9.98", "0.9.99rc1", "0.9.98", "0.9.99rc1"),  # an rc must not stamp the template default
    ("0.9.99rc1", "0.9.99", "0.9.98", "0.9.98"),  # the final must bump it
    ("0.9.99rc1", "0.9.99rc2", "0.9.99rc1", "0.9.99rc1"),  # the default is never an rc
])
def test_the_template_default_names_only_a_final(rel, monkeypatch, tmp_path, old, new, copier_old, copier_new):
    files = generated_files(old, new, copier_old, copier_new)
    monkeypatch.setattr(rel, "_git_show_text", lambda _work, spec: files[spec])
    with pytest.raises(rel.Stop, match="copier.yml"):
        rel._verify_release_generated_files(str(tmp_path), "base", "head", old, new)


@pytest.mark.parametrize("old", ["0.9.99rc0", "0.9.99RC1", "0.9.99.dev1"])
def test_a_malformed_main_version_still_stops(rel, monkeypatch, tmp_path, old):
    files = lock_files(old, "0.9.99")
    monkeypatch.setattr(rel, "_git_show_text", lambda _work, spec: files[spec])
    with pytest.raises(rel.Stop, match="main root lock/project/bumpversion versions disagree"):
        rel._verify_release_lock(str(tmp_path), "base", "head", "0.9.99")


def test_pause_and_prepare_only_take_an_rc(rel, monkeypatch):
    monkeypatch.setattr(rel, "refuse_tag_on_main", lambda *a: None)
    rel.write_state({"version": "0.9.99rc1", "finished": True})
    with pytest.raises(rel.Stop, match="pre-publication"):  # past the version check
        rel.pause_release("0.9.99rc1")
    with pytest.raises(rel.Stop, match="pre-publication"):
        rel.prepare_release("0.9.99rc1")
    for bad in ("0.9.99rc0", "0.9.99RC1"):
        with pytest.raises(rel.Stop, match="exact unfinished"):
            rel.pause_release(bad)


# ----------------------------------------------------------------------------- an rc must stay a pre-release, not Latest
def prerelease_world(rel, monkeypatch, *, prerelease=True, latest="v0.9.98", latest_code=0):
    reads = []
    monkeypatch.setattr(rel, "published_release", lambda repo, tag: reads.append(tag) or (
        None if prerelease is None else {"tag_name": tag, "draft": False, "prerelease": prerelease}))
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: reads.append(a[1]) or (latest_code, latest + "\n"))
    return reads


def test_an_rc_pre_release_that_is_not_latest_passes(rel, monkeypatch):
    reads = prerelease_world(rel, monkeypatch)
    rel.require_rc_prerelease("0.9.99rc1")
    assert reads[0] == "v0.9.99rc1"


@pytest.mark.parametrize(("world", "why"), [
    ({"prerelease": False}, "not a published pre-release"),
    ({"prerelease": None}, "not a published pre-release"),
    ({"latest": "v0.9.99rc1"}, "marks it Latest"),
    ({"latest_code": 1}, "cannot read which release is Latest"),
    ({"latest": ""}, "cannot read which release is Latest"),
])
def test_an_rc_that_is_final_or_latest_stops(rel, monkeypatch, world, why):
    prerelease_world(rel, monkeypatch, **world)
    with pytest.raises(rel.Stop, match=why):
        rel.require_rc_prerelease("0.9.99rc1")


def test_a_final_is_not_read_here(rel, monkeypatch):
    monkeypatch.setattr(rel, "published_release", lambda *a: pytest.fail("a final is not read"))
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: pytest.fail("a final is not read"))
    rel.require_rc_prerelease("0.9.99")


def hosted_tail_world(rel, monkeypatch, *, prerelease):
    rel.write_state({"version": "0.9.99rc1"})
    marker = {"version": "0.9.99rc1", "accepted": True, "acceptance_run": 5}
    monkeypatch.setattr(rel, "wait", lambda *a, **k: None)
    monkeypatch.setattr(rel, "hosted_tail_run", lambda v: {"databaseId": 9, "status": "completed", "conclusion": "success"})
    monkeypatch.setattr(rel, "hosted_marker", lambda tag: marker)
    prerelease_world(rel, monkeypatch, prerelease=prerelease)


def test_the_hosted_tail_of_an_rc_is_accepted_only_as_a_pre_release(rel, monkeypatch):
    hosted_tail_world(rel, monkeypatch, prerelease=True)
    assert rel.follow_hosted_tail("0.9.99rc1", "v0.9.99rc1", 60) == 0
    assert rel.state()["finished"] is True and rel.state()["accepted"] is True


def test_the_hosted_tail_of_an_rc_published_as_final_stops_unfinished(rel, monkeypatch):
    hosted_tail_world(rel, monkeypatch, prerelease=False)
    with pytest.raises(rel.Stop, match="not a published pre-release"):
        rel.follow_hosted_tail("0.9.99rc1", "v0.9.99rc1", 60)
    assert "finished" not in rel.state()


def test_the_release_pr_flow_checks_an_rc_right_after_it_is_published(rel, monkeypatch):
    """The check sits between the step `release published` and the publish hook, on the path the hosted tail takes."""
    from test_native_release_hosted_tail import Tail, drive

    drive(rel, monkeypatch, Tail())
    seen = []
    monkeypatch.setattr(rel, "next_version", lambda request: ("1.2.4rc1", "1.2.4rc1"))
    monkeypatch.setattr(rel, "step", lambda name, *a, **k: seen.append(name))
    monkeypatch.setattr(rel, "require_rc_prerelease", lambda v: seen.append(f"rc check {v}"))
    monkeypatch.setattr(rel, "at_published", lambda v: seen.append("at published"))
    monkeypatch.setattr(rel, "hosted_tail_owns", lambda tag: (_ for _ in ()).throw(rel.Stop("stop here")))
    with pytest.raises(rel.Stop, match="stop here"):
        rel.release_core("1.2.4rc1", "", 1, False, candidate_gate=True)
    assert seen[-3:] == ["release published", "rc check 1.2.4rc1", "at published"]
