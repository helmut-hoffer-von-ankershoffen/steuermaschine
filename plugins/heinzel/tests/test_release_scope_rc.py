"""The release-only semantic validator accepts a Core release candidate X.Y.ZrcN and the final after it (0.9.99rc1 cut)."""

import json

import pytest

from steuermaschine_heinzel.native.release_admit_lib import release_scope

MODE = b":100644 100644 " + b"1" * 40 + b" " + b"2" * 40 + b" M\0"


def copier(value):
    return f'x: 1\nheinzel_version:\n  type: str\n  default: "{value}" # bumped by the release process\n  when: false\n'


def side(version, copier_version, rows):
    return {
        "pyproject.toml": f'[project]\nname="heinzel"\nversion="{version}"\n[tool.bumpversion]\ncurrent_version="{version}"\n',
        "uv.lock": f'[[package]]\nname="heinzel"\nversion="{version}"\n',
        release_scope.PLUGIN: json.dumps({"version": version, "name": "heinzel"}),
        "copier.yml": copier(copier_version),
        release_scope.ACCEPTANCE: "FOREGROUND_UI = {\n" + "".join(f'    "{row}": ("ui", "serve"),\n' for row in rows) + "}\n",
    }


def generated(old, new, *, copier_base, copier_head, rows):
    """Base and head blobs of the release commit OLD -> NEW, as Core's release job writes them."""
    blobs = {"base": side(old, copier_base, rows), "head": side(new, copier_head, [*rows, new])}
    changed = [path for path in blobs["base"] if blobs["base"][path] != blobs["head"][path]]
    raw = b"".join(MODE + path.encode() + b"\0" for path in changed)
    return (lambda which, path: blobs[which][path].encode()), raw, blobs


CASES = [  # (old, new, copier on main, copier after): an rc leaves the copier default at the last final
    ("0.9.98", "0.9.99", "0.9.98", "0.9.99"),
    ("0.9.98", "0.9.99rc1", "0.9.98", "0.9.98"),
    ("0.9.99rc1", "0.9.99rc2", "0.9.98", "0.9.98"),
    ("0.9.99rc1", "0.9.99", "0.9.98", "0.9.99"),  # the final after its rc landed on main
    ("0.9.99rc2", "1.10.0rc12", "0.9.98", "0.9.98"),
]


@pytest.mark.parametrize(("old", "new", "copier_base", "copier_head"), CASES)
def test_validate_accepts_final_and_rc(old, new, copier_base, copier_head):
    read, raw, _ = generated(old, new, copier_base=copier_base, copier_head=copier_head, rows=[old])
    previous, paths = release_scope.validate(read, raw, new)
    assert previous == old and {"pyproject.toml", "uv.lock"} <= paths


@pytest.mark.parametrize(("old", "new", "copier_base", "copier_head"), [
    ("0.9.98", "0.9.99rc1", "0.9.98", "0.9.99rc1"),  # an rc must not become the templates' default
    ("0.9.99rc1", "0.9.99", "0.9.98", "0.9.98"),  # the final must bump the default
    ("0.9.99rc1", "0.9.99", "0.9.99rc1", "0.9.99"),  # main's default is no final
    ("0.9.99rc1", "0.9.99rc2", "0.9.97", "0.9.98"),  # an rc changes nothing there
])
def test_validate_refuses_a_wrong_copier_default(old, new, copier_base, copier_head):
    read, raw, _ = generated(old, new, copier_base=copier_base, copier_head=copier_head, rows=[old])
    with pytest.raises(release_scope.ReleaseScopeError, match="copier"):
        release_scope.validate(read, raw, new)


@pytest.mark.parametrize("junk", ["0.9.99rc0", "0.9.99rc01", "0.9.99rc", "0.9.99-rc1", "0.9.99RC1", "0.9.99a1",
                                  "0.9.99.post1", "0.9.99rc1.dev1", "01.9.99", "0.9", "0.9.99rc1 ", "v0.9.99", None])
def test_validate_refuses_junk_versions(junk):
    read, raw, _ = generated("0.9.98", "0.9.99", copier_base="0.9.98", copier_head="0.9.99", rows=["0.9.98"])
    with pytest.raises(release_scope.ReleaseScopeError, match="canonical"):
        release_scope.validate(read, raw, junk)


@pytest.mark.parametrize("junk", ["0.9.98rc0", "0.9.98-rc1", "0.9.98a1"])
def test_validate_refuses_a_junk_version_on_main(junk):
    read, raw, _ = generated(junk, "0.9.99", copier_base="0.9.97", copier_head="0.9.99", rows=[junk])
    with pytest.raises(release_scope.ReleaseScopeError, match="versions disagree"):
        release_scope.validate(read, raw, "0.9.99")


def test_release_path_version_patterns_agree_with_core():
    """`sm release candidate VERSION`, the reviewed release state and the tick timing read an rc like Core does."""
    from steuermaschine_heinzel.native import release_read
    from steuermaschine_heinzel.native.release_lib import snapshot
    from steuermaschine_heinzel.native.tick_lib import timing

    for pattern in (release_scope.VERSION, release_read.VERSION, snapshot.VERSION):
        assert all(pattern.fullmatch(v) for v in ("0.9.98", "0.9.99rc1", "1.10.0rc12"))
        assert not any(pattern.fullmatch(v) for v in ("0.9.99rc0", "0.9.99rc01", "0.9.99-rc1", "0.9.99a1", "0.9"))
    # tick timing stays final-only: it counts a publication only when it is not a pre-release
    assert timing.VERSION.fullmatch("0.9.98") and not timing.VERSION.fullmatch("0.9.99rc1")


@pytest.mark.parametrize(("old", "new"), [
    ("0.9.99", "0.9.99rc1"),  # an rc after its own final
    ("0.9.99", "0.9.98rc1"),
    ("0.9.99rc2", "0.9.99rc1"),
    ("0.9.99rc1", "0.9.98"),
    ("0.9.99", "0.9.98"),  # a lower X.Y.Z
    ("0.10.0", "0.9.99"),
])
def test_validate_refuses_a_backwards_step(old, new):
    read, raw, _ = generated(old, new, copier_base="0.9.97", copier_head="0.9.97" if "rc" in new else new, rows=[old])
    with pytest.raises(release_scope.ReleaseScopeError, match="does not move forward"):
        release_scope.validate(read, raw, new)


def test_order_is_pep440():
    versions = ["0.9.9", "0.9.10rc1", "0.9.10rc2", "0.9.10rc10", "0.9.10", "0.9.11rc1", "0.10.0rc1", "0.10.0", "1.0.0"]
    assert sorted(versions, key=release_scope.order) == versions


def copier_rows(*defaults):
    return "x: 1\n" + "".join(f'heinzel_version:\n  type: str\n  default: "{d}" # bumped by the release process\n  when: false\n'
                                 for d in defaults)


@pytest.mark.parametrize("main_copier", [
    copier_rows("0.9.98", "0.9.97"),  # two default rows: which one the templates name is unknown
    copier_rows("0.9.98", "junk"),  # any second default row counts, whatever its text
    copier_rows("0.9"),  # the default found must be a final X.Y.Z
    copier_rows("01.9.98"),
    copier_rows("0.9.98rc1"),
    copier_rows(""),
])
def test_validate_refuses_an_unclear_copier_default_after_an_rc(main_copier):
    read, raw, blobs = generated("0.9.99rc1", "0.9.99rc2", copier_base="0.9.98", copier_head="0.9.98", rows=["0.9.99rc1"])
    blobs["base"]["copier.yml"] = blobs["head"]["copier.yml"] = main_copier
    with pytest.raises(release_scope.ReleaseScopeError, match="copier needs one final"):
        release_scope.validate(read, raw, "0.9.99rc2")


# ----------------------------------------------------------------------------- an rc is read as an rc, or refused
def test_sm_release_after_words_an_rc_as_a_pre_release(capsys, monkeypatch):
    from types import SimpleNamespace

    from steuermaschine_heinzel.native.release_read_lib import chores

    monkeypatch.setattr(chores.stage, "exact", lambda read, version: chores.stage.RELEASE)
    monkeypatch.setattr(chores, "read", lambda path: None)
    chores.cmd_post(SimpleNamespace(version="0.9.99rc1"))
    rc = capsys.readouterr().out
    assert "release candidate v0.9.99rc1" in rc and "pre-release" in rc
    assert "is live on the Mini" not in rc and "stamp-released --version" not in rc and "latest=" not in rc
    chores.cmd_post(SimpleNamespace(version="0.9.99"))
    final = capsys.readouterr().out
    assert "is live on the Mini" in final and "stamp-released --version 0.9.99" in final


def test_a_serving_process_of_an_rc_reports_the_rc():
    from steuermaschine_heinzel.native.mini_lib.serve import Proc

    def version(command):
        return Proc(1, 1, 1, command).version

    assert version("/x/heinzel-v0.9.99rc1/bin/hz ui serve") == "0.9.99rc1"
    assert version("/x/heinzel-0.9.99/bin/hz ui serve") == "0.9.99"
    assert version("/x/heinzel-v0.9.99rc0/bin/hz ui serve") == ""  # never cut down to 0.9.99
    assert version("/x/heinzel-v0.9.99a1/bin/hz ui serve") == ""


def test_a_bead_released_in_an_rc_is_not_released_in_its_final():
    from steuermaschine_heinzel.native.tasks_lib import repair

    assert repair.RELEASED.findall("released_in: v0.9.99 released_at=x") == ["0.9.99"]
    assert repair.RELEASED.findall("released_in: v0.9.99rc1 released_at=x") == []
    assert repair.RELEASED.findall("released_in: v0.9.99.1") == []
