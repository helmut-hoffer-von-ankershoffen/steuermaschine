"""The generated release commit in a real clone: only version edits and changelog prose may differ from its base."""

import json
import subprocess

import pytest
from test_pipeline_common import native

from steuermaschine.engine import Refuse
from steuermaschine_heinzel.native.release_lib import release_scope


def _git(clone, *args):
    done = subprocess.run(["git", "-C", str(clone), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True, text=True)
    return done.stdout.strip()


@pytest.fixture
def release(tmp_path):
    """(clone, base, head): the commit Core's release job writes for 0.9.40 -> 0.9.41."""
    old, new = "0.9.40", "0.9.41"
    files = {
        "pyproject.toml": f'[project]\nname="heinzel"\nversion="{old}"\n[tool.bumpversion]\ncurrent_version="{old}"\n',
        "uv.lock": f'[[package]]\nname="heinzel"\nversion="{old}"\n',
        release_scope.PLUGIN: json.dumps({"version": old, "name": "heinzel"}),
        "copier.yml": f'heinzel_version:\n  type: str\n  default: "{old}" # bumped by the release process\n  when: false\n',
        release_scope.ACCEPTANCE: f'FOREGROUND_UI = {{\n    "{old}": ("ui", "serve"),\n}}\n',
        "CHANGELOG.md": "# Changelog\n",
        "Makefile": "test-parallel:\n\tpytest tests\n",
    }
    clone = tmp_path / "release"
    clone.mkdir()
    _git(clone, "init", "-q", "-b", "main")
    for path, value in files.items():
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(value)
    _git(clone, "add", "-A")
    _git(clone, "commit", "-qm", "base")
    base = _git(clone, "rev-parse", "HEAD")
    for path, value in files.items():
        if path == release_scope.ACCEPTANCE:
            value = value.replace("}\n", f'    "{new}": ("ui", "serve"),\n}}\n')
        elif path == "CHANGELOG.md":
            value += f"\n## {new}\n"
        else:
            value = value.replace(old, new)
        (clone / path).write_text(value)
    _git(clone, "commit", "-qam", "release")
    return clone, base, _git(clone, "rev-parse", "HEAD")


def test_the_commit_of_the_release_job_is_accepted(release):
    clone, base, head = release
    release_scope.validate_generated_release(str(clone), base, head, "0.9.41")


@pytest.mark.parametrize(("rename", "error"), [(False, "unsupported path"), (True, "modify existing regular files")])
def test_hosted_registration_refuses_a_neutered_or_renamed_make_target(release, tmp_path, monkeypatch, rename, error):
    from steuermaschine_heinzel.native import release_read
    from steuermaschine_heinzel.native.release_lib import exact_queue

    clone, base, _head = release
    if rename:
        _git(clone, "mv", "Makefile", "other.txt")
    else:
        (clone / "Makefile").write_text("test-parallel:\n\ttrue\n")
        _git(clone, "add", "Makefile")
    _git(clone, "commit", "-q", "--amend", "-m", "different workload")
    head, tree = _git(clone, "rev-parse", "HEAD"), _git(clone, "rev-parse", "HEAD^{tree}")
    # A local replacement would otherwise make git read the original harmless tree under the untrusted head SHA.
    _git(clone, "replace", head, _head)
    proof = release_read.CandidateProof(pr=12, head=head, base=base, tree=tree, run_id=99, run_attempt=1, job_count=12)
    monkeypatch.setattr(release_read, "release_candidate_proof", lambda *args: proof)
    monkeypatch.setattr(release_read, "release_dir", lambda: clone)
    monkeypatch.setattr(exact_queue, "source_producers", lambda *args: ("0.9.41", {"builder"}))
    with native(tmp_path), pytest.raises(Refuse, match=error):
        release_read.prepare_protected(12, head, base, tree, "d" * 64)


def test_generated_release_validation_preserves_transitive_execution_inputs(release):
    clone, base, _head = release
    (clone / "unexpected.py").write_text("print('changed execution input')\n")
    _git(clone, "add", "unexpected.py")
    _git(clone, "commit", "-q", "--amend", "-m", "unexpected source")
    with pytest.raises(release_scope.ReleaseScopeError, match="release diff must modify existing regular files"):
        release_scope.validate_generated_release(str(clone), base, _git(clone, "rev-parse", "HEAD"), "0.9.41")
