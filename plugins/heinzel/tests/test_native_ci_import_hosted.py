"""kvkq: `sm ci import-hosted RUN --head SHA` takes a hosted run as evidence only through its digested JUnit artifacts."""

import hashlib
import io
import json
import zipfile

import pytest

from steuermaschine_heinzel.native.ci_import_lib import hosted

REPO, HEAD, TREE, RUN = "o/heinzel", "a" * 40, "t" * 40, "77"
GREEN = '<testsuite><testcase name="a"/><testcase name="b"/><testcase name="c"><skipped/></testcase></testsuite>'
RED = '<testsuite><testcase name="a"><failure/></testcase></testsuite>'


def zipped(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return out.getvalue()


class Fake:
    def __init__(self, junit=None, lanes=("web-1", "web-2"), tree=TREE, head=HEAD, conclusion="success", tamper=""):
        self.blobs = {1: zipped({"manifest.json": json.dumps({"tree": tree, "lanes": list(lanes)})})}
        for n, (_lane, text) in enumerate((junit if junit is not None else {"web-1": GREEN, "web-2": GREEN}).items(), start=2):
            self.blobs[n] = zipped({"report.xml": text} if text is not None else {"readme.txt": "x"})
        names = ["focused-manifest", *(f"junit-{lane}" for lane in (junit if junit is not None else {"web-1": 0, "web-2": 0}))]
        self.artifacts = [{"id": n, "name": name, "digest": "sha256:" + hashlib.sha256(self.blobs[n]).hexdigest()} for n, name in zip(self.blobs, names, strict=True)]
        if tamper:
            next(a for a in self.artifacts if a["name"] == tamper)["digest"] = "sha256:" + "0" * 64
        self.run = {"repository": {"full_name": REPO}, "head_sha": head, "status": "completed", "conclusion": conclusion, "run_attempt": 2}

    def api(self, path):
        return {"artifacts": self.artifacts} if path.endswith("artifacts?per_page=100") else self.run

    def download(self, artifact):
        return self.blobs[artifact]


def run(fake, tree=TREE):
    return hosted.import_run(fake.api, fake.download, tree, REPO, RUN, HEAD)


def test_green_junit_of_every_lane_passes_and_skipped_cases_do_not_count():
    result = run(Fake())
    assert [(lane.name, lane.status, lane.passed, lane.skipped) for lane in result.lanes] == [("web-1", "PASSED", 2, 1), ("web-2", "PASSED", 2, 1)]
    assert result.attempt == 2 and set(result.digests) == {"focused-manifest", "junit-web-1", "junit-web-2"}


def test_a_head_mismatch_refuses():
    with pytest.raises(hosted.ImportError_, match="not of the head"):
        run(Fake(head="b" * 40))


def test_a_tree_mismatch_refuses():
    with pytest.raises(hosted.ImportError_, match="tested tree"):
        run(Fake(tree="u" * 40))


def test_truncated_junit_and_zero_cases_and_missing_files_refuse():
    with pytest.raises(hosted.ImportError_, match="truncated"):
        run(Fake(junit={"web-1": GREEN[:40], "web-2": GREEN}))
    with pytest.raises(hosted.ImportError_, match="zero test cases"):
        run(Fake(junit={"web-1": "<testsuite/>", "web-2": GREEN}))
    with pytest.raises(hosted.ImportError_, match="no JUnit XML"):
        run(Fake(junit={"web-1": None, "web-2": GREEN}))


def test_a_lane_without_junit_is_waived_never_passed():
    result = run(Fake(junit={"web-1": GREEN}))
    assert [(lane.name, lane.status) for lane in result.lanes] == [("web-1", "PASSED"), ("web-2", "WAIVED")]


def test_a_success_conclusion_over_a_failed_case_is_a_fabricated_pass():
    with pytest.raises(hosted.ImportError_, match="fabricated pass"):
        run(Fake(junit={"web-1": RED, "web-2": GREEN}))
    honest = run(Fake(junit={"web-1": RED, "web-2": GREEN}, conclusion="failure"))
    assert [lane.status for lane in honest.lanes] == ["WAIVED", "PASSED"]


def test_an_artifact_that_differs_from_its_digest_refuses():
    with pytest.raises(hosted.ImportError_, match="recorded digest"):
        run(Fake(tamper="junit-web-2"))


def test_the_command_refuses_a_worktree_not_at_the_head(tmp_path):
    from coord_kit import app_runtime

    from steuermaschine.protocols import Result
    from steuermaschine.testing import FakeCommands, invoke

    c = FakeCommands()
    c.on(["git", "-C"], Result(0, f"{'c' * 40}\n{TREE}\n", ""))
    out = invoke(app_runtime(tmp_path, c), ["ci", "import-hosted", RUN, "--head", HEAD, "--worktree", str(tmp_path)])
    assert out.exit_code == 2 and "is not at" in out.stderr and not any(call[:2] == ["gh", "api"] for call in c.calls)
