"""Only a complete, consistent drop archive retires a head; anything malformed or partial retires nothing."""

import json

import pytest

from steuermaschine_heinzel import dropped_release

HEAD = "a" * 40


def record(**over):
    data = {"version": "0.9.40", "freeze_token": "t", "release_pr_opened": {"pr": 7, "head": HEAD},
            "drop": {"version": "0.9.40", "token": "t", "evidence": {"recorded_pr": 7, "closed_prs": [7], "tag": False, "github_release": False,
                                                                       "merged_pr": False, "branch": False, "pypi": 404}}}
    data.update(over)
    return data


def write(tmp_path, name, data):
    where = tmp_path / "release-dropped"
    where.mkdir(exist_ok=True)
    (where / name).write_text(data if isinstance(data, str) else json.dumps(data))


def test_a_complete_archive_retires_its_exact_head_and_names_it(tmp_path):
    write(tmp_path, "v0.9.40-1.json", record())
    found = dropped_release.dropped_heads(tmp_path)
    assert list(found) == [HEAD] and found[HEAD].reason() == "Dropped release v0.9.40 (PR #7) cannot ship from its archived head"


@pytest.mark.parametrize(("name", "data"), [
    ("v0.9.40-1.json", "{not json"),
    ("v0.9.40-1.json", "[1]"),
    ("v0.9.41-1.json", record()),  # the file names another version
    ("v0.9.40-1.json", record(freeze_token="other")),
    ("v0.9.40-1.json", record(release_pr_opened={"pr": 7, "head": "short"})),
    ("v0.9.40-1.waiver.json", record()),
])
def test_a_malformed_or_inconsistent_archive_retires_nothing(tmp_path, name, data):
    write(tmp_path, name, data)
    assert dropped_release.dropped_heads(tmp_path) == {}


def test_a_published_surface_or_a_symlink_retires_nothing(tmp_path):
    published = record()
    published["drop"]["evidence"]["tag"] = True
    write(tmp_path, "v0.9.40-1.json", published)
    assert dropped_release.dropped_heads(tmp_path) == {}
    (tmp_path / "release-dropped" / "v0.9.40-1.json").unlink()
    (tmp_path / "real.json").write_text(json.dumps(record()))
    (tmp_path / "release-dropped" / "v0.9.40-2.json").symlink_to(tmp_path / "real.json")
    assert dropped_release.dropped_heads(tmp_path) == {}
