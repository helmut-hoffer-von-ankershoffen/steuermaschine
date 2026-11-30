"""The diff guard is rename-aware (L9, release 0.9.59): a renamed test with the same assertions is not "test removed"."""

import subprocess

from steuermaschine_heinzel.native.queue_lib import diff_guard as guard

BODY = "    value = compute(2)\n    assert value == 4\n    assert isinstance(value, int)\n"
OTHER = "".join(f"def test_other_{i}():\n    assert {i} == {i}\n\n\n" for i in range(12))


def git_diff(tmp_path, before: dict[str, str], after: dict[str, str]) -> str:
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    for files in (before, after):
        for path in tmp_path.glob("tests/*.py"):
            path.unlink()
        (tmp_path / "tests").mkdir(exist_ok=True)
        for name, text in files.items():
            (tmp_path / name).write_text(text)
        git("add", "-A")
        git("commit", "-qm", "step", "--allow-empty")
    return git("diff", "-M", "HEAD~1", "HEAD")


def deleted(diff: str) -> list[str]:
    return [text for _, _, rule, text in guard.scan(diff) if rule == "deleted"]


def test_a_test_renamed_in_place_with_the_same_assertions_passes(tmp_path):
    diff = git_diff(tmp_path, {"tests/test_a.py": f"def test_old():\n{BODY}\n\n{OTHER}"},
                    {"tests/test_a.py": f"def test_new():\n{BODY}\n\n{OTHER}"})
    assert "-def test_old" in diff and deleted(diff) == []


def test_a_test_moved_to_a_renamed_file_under_a_new_name_passes(tmp_path):
    diff = git_diff(tmp_path, {"tests/test_a.py": f"def test_old():\n{BODY}\n\n{OTHER}"},
                    {"tests/test_b.py": f"def test_new():\n{BODY}\n\n{OTHER}"})
    assert "rename from tests/test_a.py" in diff and deleted(diff) == []


def test_a_rename_that_drops_an_assertion_is_still_removed(tmp_path):
    weaker = "    value = compute(2)\n    assert isinstance(value, int)\n"
    diff = git_diff(tmp_path, {"tests/test_a.py": f"def test_old():\n{BODY}\n\n{OTHER}"},
                    {"tests/test_b.py": f"def test_new():\n{weaker}\n\n{OTHER}"})
    assert deleted(diff) == ["test removed: def test_old():"]


def test_a_deleted_test_without_a_replacement_is_still_removed(tmp_path):
    diff = git_diff(tmp_path, {"tests/test_a.py": f"def test_old():\n{BODY}\n\n{OTHER}"}, {"tests/test_a.py": OTHER})
    assert deleted(diff) == ["test removed: def test_old():"]


def test_one_added_test_replaces_only_one_removed_twin(tmp_path):
    twins = f"def test_one():\n{BODY}\n\ndef test_two():\n{BODY}\n\n{OTHER}"
    diff = git_diff(tmp_path, {"tests/test_a.py": twins}, {"tests/test_a.py": f"def test_both():\n{BODY}\n\n{OTHER}"})
    assert len(deleted(diff)) == 1
