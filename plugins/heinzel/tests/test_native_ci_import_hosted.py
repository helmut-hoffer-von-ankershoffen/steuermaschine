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


def _command_runtime(tmp_path, fake):
    from coord_kit import app_runtime

    from steuermaschine.protocols import Result
    from steuermaschine.testing import FakeCommands
    from steuermaschine_heinzel.native.admission_lib.identity import CORE

    fake.run["repository"]["full_name"] = CORE

    class Commands(FakeCommands):
        def run_bytes(self, argv, cwd, timeout, env):
            self.calls.append(list(argv))
            number = int(argv[-1].split("/")[-2])
            return (0, fake.blobs[number]) if number in fake.blobs else (1, b"")

    c = Commands()
    c.on(["git", "-C"], Result(0, f"{HEAD}\n{TREE}\n", ""))
    c.on(["gh", "api"], lambda argv: Result(0, json.dumps(fake.api(argv[-1])), ""))
    return app_runtime(tmp_path, c), c


def test_the_command_records_one_receipt_for_a_green_run(tmp_path):
    from steuermaschine.testing import invoke

    rt, _ = _command_runtime(tmp_path, Fake())
    out = invoke(rt, ["--format", "json", "ci", "import-hosted", RUN, "--head", HEAD, "--worktree", str(tmp_path)])
    assert out.exit_code == 0, out
    done = json.loads(out.stdout)
    assert done["recorded"] is True and [lane["status"] for lane in done["lanes"]] == ["PASSED", "PASSED"]
    assert rt.providers.store.load(hosted.RECEIPT, HEAD)["run_id"] == RUN


@pytest.mark.parametrize(("argv", "why"), [(["x1", "--head", HEAD], "RUN_ID must be a run id"), ([RUN, "--head", "abc"], "RUN_ID must be a run id")])
def test_the_command_refuses_a_malformed_run_or_head(tmp_path, argv, why):
    from steuermaschine.testing import invoke

    rt, c = _command_runtime(tmp_path, Fake())
    out = invoke(rt, ["ci", "import-hosted", *argv, "--worktree", str(tmp_path)])
    assert out.exit_code == 2 and why in out.stderr and not c.calls


def test_the_command_refuses_a_run_that_is_not_evidence(tmp_path):
    from steuermaschine.testing import invoke

    rt, _ = _command_runtime(tmp_path, Fake(tamper="junit-web-1"))
    out = invoke(rt, ["ci", "import-hosted", RUN, "--head", HEAD, "--worktree", str(tmp_path)])
    assert out.exit_code == 1 and f"run {RUN} is not evidence for {HEAD[:12]}" in out.stderr
    assert rt.providers.store.load(hosted.RECEIPT, HEAD) is None


def test_the_command_refuses_an_unreadable_api_and_an_undownloadable_artifact(tmp_path):
    from steuermaschine.protocols import Result
    from steuermaschine.testing import invoke

    rt, c = _command_runtime(tmp_path, Fake())
    c.on(["gh", "api"], Result(1, "", "HTTP 404"))
    out = invoke(rt, ["ci", "import-hosted", RUN, "--head", HEAD, "--worktree", str(tmp_path)])
    assert out.exit_code == 1 and "not evidence" in out.stderr
    fake = Fake()
    rt, _ = _command_runtime(tmp_path, fake)
    fake.blobs.pop(2)
    out = invoke(rt, ["ci", "import-hosted", RUN, "--head", HEAD, "--worktree", str(tmp_path)])
    assert out.exit_code == 1 and "cannot download artifact 2" in out.stderr
