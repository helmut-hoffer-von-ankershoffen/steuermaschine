"""Core's release workflows on main, read every queue tick (RCA 2026-12-21, section 3, fix 3).

On 21 Dec 2026 Release tag ended `startup_failure` six times in a row (11:54 to 15:59 UTC) and nothing saw it for five
hours: the queue and `sm why main` read only the CI workflow, and Release tag is normally `skipped` on a push.

Each tick makes ONE conditional list read of Core's newest runs on main (`actions/runs?branch=main`, with the ETag of
the last answer kept in release-watch.json: an unchanged list answers 304, which GitHub does not count against the rate
limit, and the kept rows are used). For every release workflow (setting release_watch_workflows, default WORKFLOWS) its newest completed run decides:
- failure, startup_failure or timed_out: the ALERT `release-workflow:FILE` names the workflow, the run URL and the
  conclusion;
- success: the alarm is cleared;
- cancelled: skipped over (a newer push replaced it);
- skipped: skipped over, but it proves the workflow file started, so an older `startup_failure` behind it no longer
  holds (an older `failure` does: a skipped push run after a failed tag says nothing about that tag).
Runs whose head branch is an RC tag (`v*rc*`, release-branch RCs publish this way) count like runs on main: they are
read in a second conditional list read (`event=push`, kept as tag_etag/tag_runs), and an unreadable one changes nothing.
A workflow without a run in the listed window keeps its last verdict. A failing run newer than the one an ALERT was
acknowledged for raises it again. An unreadable list changes nothing (it is logged): no verdict from a missing answer.

Review unit: this file.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ... import state as statedir
from . import edge, hzlib

WORKFLOWS = ("release-tag.yml", "publish.yml", "release-tail.yml", "release-chain.yml", "candidate.yml", "edge.yml")
BAD = ("failure", "startup_failure", "timed_out")
PASSED_OVER = ("cancelled",)
PER_PAGE = 50
RC_TAG = re.compile(r"^v\d[^/]*rc[^/]*$")
STATE = "release-watch.json"
PREFIX = "release-workflow:"
FIELDS = ("id", "name", "path", "event", "status", "conclusion", "head_branch", "head_sha", "created_at", "html_url")


class ReleaseWatchSettings(BaseModel):
    """Settings of the release-workflow watch (mixin of the plugin's table)."""

    release_watch_workflows: list[str] = Field(list(WORKFLOWS), description="Core's release workflow files the queue tick watches "
                                               "on main: the newest completed run of each that ended failure, startup_failure or "
                                               "timed_out raises the ALERT release-workflow:FILE; an empty list turns the watch off.")


def workflows() -> tuple[str, ...]:
    configured = edge.setting("release_watch_workflows")
    return tuple(str(w) for w in configured) if isinstance(configured, list) else WORKFLOWS


def key(workflow: str) -> str:
    return f"{PREFIX}{workflow}"


def workflow_of(run: dict[str, Any]) -> str:
    """The workflow file of RUN (`.github/workflows/release-tag.yml` -> `release-tag.yml`); '' for dynamic ones."""
    path = str(run.get("path") or "").split("@", 1)[0]
    return path.removeprefix(".github/workflows/") if path.startswith(".github/workflows/") else ""


def verdict(rows: list[dict[str, Any]], workflow: str) -> dict[str, Any] | None:
    """The run that breaks WORKFLOW now, None when its newest completed run is fine, {} when RUNS has no verdict for it."""
    seen_skip = False
    mine = [r for r in rows if workflow_of(r) == workflow and r.get("status") == "completed" and is_release_ref(r.get("head_branch"))]
    for run in sorted(mine, key=lambda r: int(r.get("id") or 0), reverse=True):
        conclusion = run.get("conclusion")
        if conclusion in PASSED_OVER:
            continue
        if conclusion == "skipped":
            seen_skip = True
            continue
        if conclusion in BAD and not (conclusion == "startup_failure" and seen_skip):
            return run
        return None
    return None if seen_skip else {}


def is_release_ref(branch: Any) -> bool:
    return branch == "main" or bool(isinstance(branch, str) and RC_TAG.match(branch))


def text(workflow: str, run: dict[str, Any], streak: int) -> str:
    name = run.get("name") or workflow
    on = "main" if run.get("head_branch") == "main" else f"tag {run.get('head_branch')}"
    more = f" ({streak} runs in a row)" if streak > 1 else ""
    return (f"RELEASE WORKFLOW BROKEN: {name} ({workflow}) on Core {on} ended {run.get('conclusion')}{more}: {run.get('html_url')} "
            f"(commit {str(run.get('head_sha') or '')[:8]}, {run.get('created_at')}); no release can pass it: fix it on main, "
            f"then sm why {run.get('id')}")


def streak(rows: list[dict[str, Any]], workflow: str, conclusion: str) -> int:
    """How many of WORKFLOW's newest completed runs in a row ended CONCLUSION (cancelled passed over, skipped not)."""
    count = 0
    mine = [r for r in rows if workflow_of(r) == workflow and r.get("status") == "completed"]
    for run in sorted(mine, key=lambda r: int(r.get("id") or 0), reverse=True):
        if run.get("conclusion") in PASSED_OVER:
            continue
        if run.get("conclusion") != conclusion:
            break
        count += 1
    return count


def parse(code: int, out: str) -> tuple[int, str, Any]:
    """(HTTP status, ETag, JSON body) of one `gh api -i` answer; status 0 when there is no header block."""
    raw = out.replace("\r\n", "\n")
    head, _, body = raw.partition("\n\n")
    first = head.split("\n", 1)[0].split()
    if len(first) < 2 or not first[0].startswith("HTTP/"):
        return 0, "", None
    etag = next((line.split(":", 1)[1].strip() for line in head.split("\n")[1:] if line.lower().startswith("etag:")), "")
    try:
        data = json.loads(body) if body.strip() else None
    except ValueError:
        data = None
    return int(first[1]) if first[1].isdigit() else 0, etag, data


def read(known: dict[str, Any], tags: bool = False) -> tuple[list[dict[str, Any]] | None, str, str]:
    """(rows, etag, why): the newest runs on Core's main (TAGS: the newest push runs, kept when their branch is an RC tag)
    in ONE conditional read; the kept rows on 304."""
    selector = "event=push" if tags else "branch=main"
    url = f"repos/{hzlib.CORE}/actions/runs?{selector}&per_page={PER_PAGE}&exclude_pull_requests=true"
    prefix = "tag_" if tags else ""
    etag = str(known.get(prefix + "etag") or "")
    kept = known.get(prefix + "runs")
    header = ["-H", f"If-None-Match: {etag}"] if etag and isinstance(kept, list) else []
    code, out = hzlib.gh("api", url, "-i", *header)
    status, new_etag, data = parse(code, out)
    if status == 304 and header:
        return list(kept or []), etag, ""
    runs = data.get("workflow_runs") if isinstance(data, dict) and status == 200 else None
    if not isinstance(runs, list):
        return None, etag, f"gh api exit {code}, HTTP {status or '?'}"
    rows = [{name: run.get(name) for name in FIELDS} for run in runs if isinstance(run, dict)]
    return [r for r in rows if not tags or is_release_ref(r.get("head_branch"))], new_etag, ""


def read_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True) + "\n")
    tmp.replace(path)


def judge(rows: list[dict[str, Any]], alarmed: dict[str, int], watched: tuple[str, ...] = WORKFLOWS
          ) -> tuple[dict[str, str], list[str], dict[str, int]]:
    """({key: ALERT text} to raise, [keys] to clear, the alarmed run per workflow afterwards) for ROWS. A workflow no
    longer WATCHED has its alarm cleared."""
    raise_: dict[str, str] = {}
    clear = [key(w) for w in alarmed if w not in watched]
    after = {w: run for w, run in alarmed.items() if w in watched}
    for workflow in watched:
        found = verdict(rows, workflow)
        if found == {}:
            continue  # no run of it in the window: the last verdict stands
        if found is None:
            if workflow in after:
                clear.append(key(workflow))
                after.pop(workflow)
            continue
        raise_[key(workflow)] = text(workflow, found, streak(rows, workflow, str(found.get("conclusion"))))
        after[workflow] = int(found.get("id") or 0)
    return raise_, clear, after


def tick(log: Callable[[str], None]) -> dict[str, str]:
    """One tick (module doc): the ALERTs raised now, by key."""
    path = statedir.path(STATE)
    known = read_state(path)
    watched = workflows()
    if not watched and not known.get("alarmed"):
        return {}
    rows, etag, why = read(known) if watched else ([], str(known.get("etag") or ""), "")
    if rows is None:
        log(f"release workflows: main's runs unreadable ({why}); verdicts unchanged")
        return {}
    tag_rows, tag_etag, tag_why = read(known, tags=True) if watched else ([], "", "")
    if tag_rows is None:
        log(f"release workflows: RC tag runs unreadable ({tag_why}); verdicts unchanged")
        return {}
    rows = [*rows, *(r for r in tag_rows if r.get("id") not in {m.get("id") for m in rows})]
    alarmed = {str(k): int(v) for k, v in (known.get("alarmed") or {}).items() if isinstance(v, int)}
    raise_, clear, after = judge(rows, alarmed, watched)
    for name in clear:
        edge.clear_alarm(name)
        log(f"release workflows: {name} cleared")
    for name, message in raise_.items():
        workflow = name.removeprefix(PREFIX)
        if alarmed.get(workflow) not in (None, after[workflow]):
            edge.clear_alarm(name)  # a newer failing run: the ack of the older one does not cover it
        if alarmed.get(workflow) != after[workflow]:
            log(f"release workflows: ALERT {message}")
        edge.raise_alarm(name, "ALERT", message)
    write_state(path, {"etag": etag, "runs": [r for r in rows if r.get("head_branch") == "main"], "tag_etag": tag_etag,
                       "tag_runs": [r for r in rows if r.get("head_branch") != "main"], "alarmed": after})
    return raise_
