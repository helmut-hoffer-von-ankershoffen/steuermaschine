"""Import one hosted CI run as admission evidence (kvkq), never by trusting its conclusion.

The run must be of the head (head_sha), its manifest artifact must name this worktree's tree, and every JUnit artifact
is downloaded by id and checked against the digest GitHub recorded. Every testcase is parsed: a lane PASSED only with at
least one case that passed and none that failed or errored; skipped cases never count as passed. A lane of the plan
(the manifest's `lanes`, written by the focused job) without such evidence is WAIVED, never PASSED. A run whose
conclusion is success while a JUnit file shows a failure is refused (a fabricated pass). The receipt is written per
head; admission reads it in a later slice.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Callable
from typing import Any
from xml.etree import ElementTree

from steuermaschine.models import Model

RECEIPT = "heinzel.ci.hosted-import"  # store kind; key: the head SHA
MANIFEST = "focused-manifest"  # the artifact with manifest.json: {"tree": SHA, "lanes": [NAME, ...]}
JUNIT_PREFIX = "junit-"  # a JUnit artifact per lane: junit-LANE
MAX_ZIP = 64 * 1024 * 1024


class ImportError_(ValueError):
    """The run cannot be evidence: nothing is recorded."""


class Lane(Model):
    name: str
    status: str  # PASSED | WAIVED
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    files: list[str] = []


class HostedImport(Model):
    run_id: str
    attempt: int
    head: str
    tree: str
    conclusion: str
    lanes: list[Lane] = []
    digests: dict[str, str] = {}  # artifact name -> sha256 of its zip
    recorded: bool = False

    def render(self) -> list[str]:
        return [*(f"{lane.status:<7} {lane.name}: {lane.passed} passed, {lane.failed} failed, {lane.skipped} skipped" for lane in self.lanes),
                f"run {self.run_id} attempt {self.attempt} on {self.head[:12]} (tree {self.tree[:12]}): "
                f"{sum(1 for lane in self.lanes if lane.status == 'PASSED')} passed, {sum(1 for lane in self.lanes if lane.status == 'WAIVED')} waived"
                + ("; receipt recorded" if self.recorded else "")]


def unzip(blob: bytes, name: str) -> dict[str, bytes]:
    if len(blob) > MAX_ZIP:
        raise ImportError_(f"the artifact {name} is larger than {MAX_ZIP} bytes")
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            return {info.filename: archive.read(info) for info in archive.infolist() if not info.is_dir()}
    except (zipfile.BadZipFile, OSError) as exc:
        raise ImportError_(f"the artifact {name} is not a readable zip: {exc}") from None


def count_cases(files: dict[str, bytes], name: str) -> tuple[int, int, int, list[str]]:
    """(passed, failed, skipped, xml files) over every testcase of every XML file of one artifact."""
    xmls = sorted(f for f in files if f.endswith(".xml"))
    if not xmls:
        raise ImportError_(f"the artifact {name} holds no JUnit XML file")
    passed = failed = skipped = 0
    for path in xmls:
        try:
            root = ElementTree.fromstring(files[path])
        except ElementTree.ParseError as exc:
            raise ImportError_(f"{name}/{path} is not complete JUnit XML (truncated?): {exc}") from None
        cases = list(root.iter("testcase"))
        if not cases:
            raise ImportError_(f"{name}/{path} has zero test cases")
        for case in cases:
            if case.find("failure") is not None or case.find("error") is not None:
                failed += 1
            elif case.find("skipped") is not None:
                skipped += 1
            else:
                passed += 1
    return passed, failed, skipped, xmls


def import_run(api: Callable[[str], Any], download: Callable[[int], bytes], tree_of_head: str, repo: str, run_id: str, head: str) -> HostedImport:
    """`api(path)` returns the JSON of a GitHub REST path; `download(artifact_id)` the zip bytes of an artifact."""
    run = api(f"repos/{repo}/actions/runs/{run_id}")
    if not isinstance(run, dict):
        raise ImportError_(f"run {run_id} cannot be read")
    if str((run.get("repository") or {}).get("full_name") or "") != repo:
        raise ImportError_(f"run {run_id} is not a run of {repo}")
    if run.get("head_sha") != head:
        raise ImportError_(f"run {run_id} is of {str(run.get('head_sha'))[:12]}, not of the head {head[:12]}")
    if run.get("status") != "completed":
        raise ImportError_(f"run {run_id} has not completed")
    listing = api(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100")
    artifacts = {str(a.get("name")): a for a in (listing or {}).get("artifacts", []) if isinstance(a, dict) and not a.get("expired")}
    digests: dict[str, str] = {}

    def fetch(name: str) -> dict[str, bytes]:
        art = artifacts.get(name)
        if art is None:
            raise ImportError_(f"run {run_id} has no artifact {name}")
        blob = download(int(art["id"]))
        actual = hashlib.sha256(blob).hexdigest()
        recorded = str(art.get("digest") or "")
        if recorded != f"sha256:{actual}":
            raise ImportError_(f"the artifact {name} does not match its recorded digest ({recorded or 'none'} vs sha256:{actual[:12]}...)")
        digests[name] = actual
        return unzip(blob, name)

    files = fetch(MANIFEST)
    try:
        manifest = json.loads(files.get("manifest.json", b""))
    except ValueError:
        raise ImportError_(f"the artifact {MANIFEST} has no readable manifest.json") from None
    if not isinstance(manifest, dict) or manifest.get("tree") != tree_of_head:
        raise ImportError_(f"the run tested tree {str((manifest or {}).get('tree'))[:12]}, not this head's tree {tree_of_head[:12]}")
    plan = [str(n) for n in manifest.get("lanes") or []]
    if not plan:
        raise ImportError_("the manifest names no lane")
    lanes = []
    for lane in plan:
        name = JUNIT_PREFIX + lane
        if name not in artifacts:
            lanes.append(Lane(name=lane, status="WAIVED"))
            continue
        passed, failed, skipped, xmls = count_cases(fetch(name), name)
        if failed and run.get("conclusion") == "success":
            raise ImportError_(f"run {run_id} concluded success but {name} records {failed} failed case(s): a fabricated pass")
        lanes.append(Lane(name=lane, status="PASSED" if passed and not failed else "WAIVED", passed=passed, failed=failed, skipped=skipped, files=xmls))
    return HostedImport(run_id=str(run_id), attempt=int(run.get("run_attempt") or 1), head=head, tree=tree_of_head,
                        conclusion=str(run.get("conclusion") or ""), lanes=lanes, digests=digests)
