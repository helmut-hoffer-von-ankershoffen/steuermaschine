"""The stage table of one release, cut to LIVE-OK, from GitHub run timings (`sm why VERSION`).

Stages: candidate CI, merge, tag and release, PyPI, compose, acceptance (and one row per shard job), Mini follow, iOS.
PyPI, compose and acceptance come from the runs the local driver recorded, else from the one run of Core's hosted tail.
`stage_rows` is pure (facts in, rows out); `gather` reads the facts from GitHub and the receipts; `record` keeps the
rows in the state directory (stages/vX.Y.Z.json) so the table survives the expiry of old runs. Read-only except `record`.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from steuermaschine.models import Model

from .go_lib import probes
from .queue_lib import hzlib
from .release_lib import ios, stage

CORE, PLUGINS = hzlib.CORE, hzlib.PLUGINS
HOSTED_TAIL = "release-tail.yml"  # Core's hosted release tail (ADR 0172)
HOSTED_ACCEPTANCE = "Published-build acceptance / "  # the job name prefix of its acceptance.yml call


class Stage(Model):
    name: str
    start: str = ""
    end: str = ""
    result: str = ""

    @property
    def seconds(self) -> int | None:
        a, b = parse(self.start), parse(self.end)
        return None if a is None or b is None else max(0, int(b - a))


def parse(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


def minutes(seconds: int | None) -> str:
    return "?" if seconds is None else f"{seconds // 60}m{seconds % 60:02d}s"


@dataclass
class Facts:
    ci: list[dict[str, Any]]  # runs of the CI workflow at the release PR head: createdAt, updatedAt, conclusion
    merged_at: str
    released_at: str  # the GitHub release is published
    pypi: dict[str, Any] | None  # a run: createdAt, updatedAt, conclusion
    compose: dict[str, Any] | None
    acceptance: dict[str, Any] | None  # a run with `jobs` (name, startedAt, completedAt, conclusion)
    live_at: str  # LIVE-OK recorded by the driver
    ios: dict[str, Any] | None  # the iOS receipt: started, at, clean
    promoted_at: str = ""  # a candidate with a plain number that became the release: it had no release pull request


def zulu(value: str) -> str:
    """A receipt's ISO stamp (`+00:00`) as the rows write theirs (`Z`); empty stays empty."""
    return value.replace("+00:00", "Z") if value else ""


def stamp(value: Any) -> str:
    """A GitHub time, empty for the zero time `gh` prints for what has not happened."""
    return "" if str(value or "").startswith("0001-") else str(value or "")


def run_stage(name: str, run: dict[str, Any] | None) -> Stage:
    if not run:
        return Stage(name=name)
    return Stage(name=name, start=stamp(run.get("startedAt") or run.get("createdAt")), end=stamp(run.get("updatedAt") or run.get("completedAt")),
                 result=str(run.get("conclusion") or run.get("status") or ""))


def stage_rows(f: Facts) -> list[Stage]:
    """The rows in order. A missing fact leaves the row's times empty (shown as `-`)."""
    ci_start = min((str(r.get("createdAt") or "") for r in f.ci if r.get("createdAt")), default="")
    ci_end = max((str(r.get("updatedAt") or "") for r in f.ci if r.get("updatedAt")), default="")
    ci_result = "" if not f.ci else ("success" if all(r.get("conclusion") == "success" for r in f.ci) else "failure")
    rows = [Stage(name="candidate CI", start=ci_start, end=ci_end, result=ci_result),
            Stage(name="merge", start=ci_end, end=f.merged_at, result="merged" if f.merged_at else ""),
            Stage(name="tag and release", start=f.merged_at, end=f.released_at, result="published" if f.released_at else ""),
            run_stage("PyPI", f.pypi), run_stage("compose", f.compose), run_stage("acceptance", f.acceptance)]
    accepted_end = rows[5].end
    if f.promoted_at:
        rows = rows[3:]  # cut on its own branch: no candidate CI of a pull request, no merge
    for job in (f.acceptance or {}).get("jobs") or []:
        rows.append(Stage(name=f"  shard {job.get('name')}", start=stamp(job.get("startedAt")), end=stamp(job.get("completedAt")), result=str(job.get("conclusion") or "")))
    if f.promoted_at:
        rows.append(Stage(name="on Beta", start=f.released_at, end=f.promoted_at, result="promoted"))
    rows.append(Stage(name="Mini follow", start=f.promoted_at or accepted_end, end=f.live_at, result="LIVE-OK" if f.live_at else ""))
    if f.ios:
        started = datetime.fromtimestamp(float(f.ios["started"]), UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if f.ios.get("started") else ""
        result = "clean" if f.ios.get("clean") else ("running" if f.ios.get("running") else "NOT-CLEAN")
        if ios.unconfirmed(f.ios) and f.ios.get("build"):  # owner decision 2026-12-15: said, not gated
            result += f", build {f.ios['build']} {ios.UNPUBLISHED}"
        rows.append(Stage(name="iOS (TestFlight)", start=started, end=ios.finished_at(f.ios), result=result))
        rows += [Stage(name=f"  ios {name}", start=zulu(start), end=zulu(end)) for name, start, end in ios.phase_spans(f.ios)]
    else:
        rows.append(Stage(name="iOS (TestFlight)"))
    return rows


def total_seconds(rows: list[Stage], stage: str = "Mini follow", result: str = "LIVE-OK") -> int | None:
    """Elapsed from candidate CI start to the recorded successful endpoint."""
    start = next((parse(row.start) for row in rows if row.name == "candidate CI"), None)
    end = next((parse(row.end) for row in rows if row.name == stage and row.result == result), None)
    return int(end - start) if start is not None and end is not None and end >= start else None


def render(rows: list[Stage]) -> list[str]:
    width = max(len(r.name) for r in rows)
    out = [f"{r.name.ljust(width)}  {(r.start[11:19] or '-').ljust(8)} -> {(r.end[11:19] or '-').ljust(8)}  {minutes(r.seconds).rjust(7)}  {r.result}".rstrip() for r in rows]
    accepted = total_seconds(rows, "acceptance", "success")
    if accepted is not None:
        out.append(f"{'TOTAL cut to hosted acceptance'.ljust(width)}  {minutes(accepted).rjust(28)}")
    if not any(r.name == "candidate CI" for r in rows):
        return out  # a promoted candidate: how long it stayed on Beta was a choice, not a duration of the work
    return [*out, f"{'TOTAL cut to LIVE-OK'.ljust(width)}  {minutes(total_seconds(rows)).rjust(28)}"]


# ----------------------------------------------------------------------------- reading
def run_view(w: probes.World, repo: str, run_id: Any) -> dict[str, Any] | None:
    if not isinstance(run_id, int):
        return None
    try:
        found = w.gh_json(["run", "view", str(run_id), "-R", repo, "--json", "createdAt,startedAt,updatedAt,conclusion,status,jobs"], timeout=30)
    except RuntimeError:
        return None
    return found if isinstance(found, dict) else None


def hosted_tail(w: probes.World, version: str, receipt: dict[str, Any]) -> dict[str, Any] | None:
    """The run of Core's hosted tail for VERSION: the one the receipt names, else the newest with its run name."""
    run_id = receipt.get("hosted_tail_run")
    if not isinstance(run_id, int):
        try:
            rows = w.gh_json(["run", "list", "-R", CORE, "--workflow", HOSTED_TAIL, "--json", "databaseId,displayTitle,createdAt", "-L", "40"], timeout=30)
        except RuntimeError:
            return None
        found = [r for r in rows or [] if r.get("displayTitle") == f"Release tail v{version}"]
        run_id = max(found, key=lambda r: str(r.get("createdAt") or ""))["databaseId"] if found else None
    return run_view(w, CORE, run_id)


def hosted_span(parts: list[dict[str, Any]], done: bool = True) -> dict[str, Any] | None:
    """Several steps or jobs of the hosted tail as one stage; `done` False: more of them may still appear."""
    ran = [p for p in parts if p.get("conclusion") != "skipped" and stamp(p.get("startedAt"))]
    if not ran:
        return None
    ended = [stamp(p.get("completedAt")) for p in ran]
    bad = next((str(p["conclusion"]) for p in ran if p.get("conclusion") not in (None, "", "success")), "")
    complete = done and all(p.get("conclusion") for p in parts)
    return {"startedAt": min(stamp(p.get("startedAt")) for p in ran), "completedAt": max(ended) if all(ended) and (complete or bad) else "",
            "conclusion": bad or ("success" if complete else ""), "status": "in_progress"}


def hosted_stages(run: dict[str, Any] | None) -> dict[str, dict[str, Any] | None]:
    """PyPI, compose (steps of the tail's publish job) and acceptance (its called jobs) of one hosted tail run."""
    jobs = (run or {}).get("jobs") or []
    steps = next((j.get("steps") or [] for j in jobs if str(j.get("name")).startswith("Publish Core and compose")), [])
    names = [str(s.get("name")) for s in steps]

    def between(first: str, last: str) -> dict[str, Any] | None:
        a, b = (next((i for i, n in enumerate(names) if n.startswith(mark)), None) for mark in (first, last))
        return None if a is None or b is None else hosted_span(steps[a:b + 1])

    called = [j | {"name": str(j.get("name")).removeprefix(HOSTED_ACCEPTANCE)} for j in jobs if str(j.get("name")).startswith(HOSTED_ACCEPTANCE)]
    # GitHub lists a dependent job only once its needs finished, so the recording job closes the stage.
    closed = (run or {}).get("status") == "completed" or any(j.get("name") == "Record release/acceptance" and j.get("conclusion") for j in jobs)
    acceptance = hosted_span(called, closed)
    return {"pypi": between("Publish the exact GitHub release bytes", "Verify PyPI serves"),
            "compose": between("Compose the standard app", "Bind the bytes acceptance proves"),
            "acceptance": None if acceptance is None else acceptance | {"jobs": called}}


def pull_request_facts(w: probes.World, version: str) -> tuple[list[dict[str, Any]], str]:
    try:
        rows = w.gh_json(["pr", "list", "-R", w.repo, "--state", "merged", "--search", f"v{version} in:title", "--json", "title,headRefOid,mergedAt", "-L", "10"], timeout=30) or []
        pr = next(r for r in rows if version in str(r.get("title")))
        runs = w.gh_json(["run", "list", "-R", w.repo, "--commit", pr["headRefOid"], "--json", "workflowName,createdAt,updatedAt,conclusion", "-L", "40"], timeout=30) or []
    except (RuntimeError, StopIteration, KeyError):
        return [], ""
    return [r for r in runs if r.get("workflowName") == "CI"], str(pr.get("mergedAt") or "")


def released_at(w: probes.World, version: str) -> tuple[str, str]:
    """(when it was published, when a candidate was promoted or "")."""
    try:
        found = w.gh_json(["release", "view", f"v{version}", "-R", w.repo, "--json", "publishedAt,isPrerelease,assets"], timeout=30) or {}
    except RuntimeError:
        return "", ""
    record = next((str(a.get("createdAt") or "") for a in found.get("assets") or [] if isinstance(a, dict) and a.get("name") == stage.RECORD), "")
    return str(found.get("publishedAt") or ""), "" if found.get("isPrerelease") else record


def gather(w: probes.World, version: str, receipt: dict[str, Any], *, persist: bool = True) -> list[Stage]:
    saved = read_record(w.state_dir, version)
    ci, merged = pull_request_facts(w, version)
    tail = {"pypi": run_view(w, CORE, receipt.get("pypi_run_id")), "compose": run_view(w, PLUGINS, receipt.get("compose_run_id")),
            "acceptance": run_view(w, CORE, receipt.get("acceptance_run_id"))}
    if not any(receipt.get(f"{key}_run_id") for key in tail):  # no run of the local driver: Core's hosted tail did these
        tail = hosted_stages(hosted_tail(w, version, receipt))
    published, promoted = released_at(w, version)
    facts = Facts(ci=ci, merged_at=merged, released_at=published, promoted_at=promoted, **tail, live_at=str(saved.get("live_at") or ""),
                  ios=ios.read_receipt(w.state_dir, version))
    rows = stage_rows(facts)
    old = {r["name"]: r for r in saved.get("stages", [])}
    rows = [r if r.start or r.end else Stage.model_validate(old[r.name]) if r.name in old else r for r in rows]  # an expired run keeps its recorded row
    if persist:
        record(w.state_dir, version, rows, str(saved.get("live_at") or ""))
    return rows


# ----------------------------------------------------------------------------- recording
def record_path(state_dir: Path, version: str) -> Path:
    return state_dir / "stages" / f"v{version}.json"


def read_record(state_dir: Path, version: str) -> dict[str, Any]:
    try:
        data = json.loads(record_path(state_dir, version).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record(state_dir: Path, version: str, rows: list[Stage], live_at: str) -> None:
    target = record_path(state_dir, version)
    with contextlib.suppress(OSError), state_lock(target):
        stamp = read_record(state_dir, version).get("live_at") or live_at
        write_state(target, {"version": version, "live_at": stamp, "stages": [r.model_dump() for r in rows]})


def mark_live(state_dir: Path, version: str, now: float) -> bool:
    """Record the first LIVE-OK observation, retaining any recorded stage timings."""
    target = record_path(state_dir, version)
    with contextlib.suppress(OSError):
        with state_lock(target):
            saved = read_record(state_dir, version)
            if saved.get("version") != version or not saved.get("live_at"):
                stamp = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                write_state(target, {**saved, "version": version, "live_at": stamp})
        return True
    return False


@contextlib.contextmanager
def state_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f"{path.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_state(path: Path, data: dict[str, Any]) -> None:
    partial = path.with_name(f"{path.name}.partial")
    partial.write_text(json.dumps(data, indent=2) + "\n")
    partial.replace(path)


# ----------------------------------------------------------------------------- the Core release window
# A Core release between its cut and its LIVE-OK (`sm mini update` reads it; the sm follower no longer waits for it, it
# waits only while a release driver step holds the runner's lock). The driver opens it when it resumes an unfinished
# release and removes it at LIVE-OK, when the release finished without an acceptance, or when a pause succeeded.
def window_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".cache" / "sm-core-release-window"


def window_version(path: Path) -> str | None:
    with contextlib.suppress(OSError, ValueError):
        if not path.is_symlink():
            saved = json.loads(path.read_text())
            if isinstance(saved, dict) and isinstance(version := saved.get("version"), str):
                return version
    return None


def open_window(version: str, now: float, home: Path | None = None) -> bool:
    """Open the window of VERSION; True when this call wrote it (a resume of the same release keeps the earlier one)."""
    path = window_path(home)
    with contextlib.suppress(OSError), state_lock(path):
        if window_version(path) != version:
            stamp = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            write_state(path, {"version": version, "opened": stamp})
            return True
    return False


def close_window(version: str, home: Path | None = None) -> None:
    path = window_path(home)
    with contextlib.suppress(OSError), state_lock(path):
        if window_version(path) == version:
            path.unlink()


def reconcile_live_window(state_dir: Path, version: str, now: float) -> bool:
    """Record LIVE-OK and remove only its window, even if another cut has started during verification."""
    path = window_path()
    with contextlib.suppress(OSError), state_lock(path):
        if window_version(path) == version and mark_live(state_dir, version, now):
            path.unlink()
            return True
    return False
