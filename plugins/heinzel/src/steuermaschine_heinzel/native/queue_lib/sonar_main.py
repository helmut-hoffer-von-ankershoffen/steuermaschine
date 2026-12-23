"""The ALERT `main-sonar`: Core's job "Sonar ratings" is red on main, with the finding that did it and the two ways out.

23 Dec 2026: v0.9.99rc35 was refused at its signing, because main's security rating had fallen to C by a false alarm. The pull
request could not show it: the line was old, only a new way led to it. The job says "security is C", never why, and nobody
saw it for 15 minutes. So the queue tick looks at the ratings job of main's newest push run, also while the rest of the run
still goes, asks SonarCloud which finding is open, and GitHub how old its line is.

A finding that was closed as a false positive needs a new analysis: the ratings job alone judges the old one again and stays
red, so the command named is the rerun of the scan. While the ratings are red the build timer cuts nothing (`red`): Core would
refuse the signing anyway.

`q` is the queue module (state, log, readers). A verdict is read once per attempt of a run.
"""

from __future__ import annotations

from typing import Any

from steuermaschine.github.sonar import Sonar, urllib_fetch

from . import core_facts, hzlib, main_lanes

KEY = "main-sonar"
STATE = "main_sonar"
RATINGS, SCAN = "Sonar ratings", "Sonar scan"
HARD = ("BLOCKER", "CRITICAL", "MAJOR", "MINOR", "INFO")
SHOWN = 3
FETCH = urllib_fetch  # a test puts its own answers here
BLAME = """query($owner:String!,$name:String!,$sha:String!,$path:String!){repository(owner:$owner,name:$name){object(expression:$sha){... on Commit{
blame(path:$path){ranges{startingLine endingLine commit{oid committedDate}}}}}}}"""


def judged(q: Any) -> tuple[dict[str, Any], list[dict[str, Any]], str] | None:
    """(run, its jobs, the conclusion of its ratings job) of main's newest push run; "" when this attempt is judged already or its
    ratings job has not ended: what was known stays, never the verdict of an older commit. None when it cannot be read."""
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", core_facts.ci_file(), "--branch", "main", "-L", "8",
                     "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt,event", default=None)
    if not isinstance(rows, list) or not all(q.valid_main_run(row) for row in rows):
        return None
    before = q.load().get(STATE) or {}
    row = next((row for row in main_lanes.split_runs(rows)[0] if row.get("event") == "push"), None)
    if row is None:
        return None
    if (before.get("run"), before.get("attempt")) == (row["databaseId"], row["attempt"]):
        return row, [], ""
    jobs = q.attempt_jobs(row["databaseId"], row["attempt"]) or []
    ended = next((job.get("conclusion") for job in jobs if job["name"] == RATINGS and job.get("status") == "completed"), None)
    return row, jobs, str(ended) if ended in ("success", "failure") else ""


def findings(sha: str) -> tuple[list[str], str]:
    """(one line per open bug or vulnerability of main, the worst first; why there is none)."""
    project = hzlib.CORE.replace("/", "_")
    data, why = Sonar(project, fetch=FETCH).get("issues/search", {"componentKeys": project, "branch": "main", "issueStatuses": "OPEN,CONFIRMED",
                                                                  "types": "VULNERABILITY,BUG", "ps": 50})
    rows = data.get("issues")
    if why or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return [], f"SonarCloud does not name the finding ({why or 'no list'})"
    rows.sort(key=lambda row: HARD.index(row["severity"]) if row.get("severity") in HARD else len(HARD))
    out = []
    for row in rows[:SHOWN]:
        file, line = str(row.get("component") or "?").removeprefix(f"{project}:"), row.get("line")
        out.append(f"{row.get('rule')} ({row.get('severity')}) in {file}" + (f":{line}, {age(sha, file, line)}" if type(line) is int else "")
                   + f": {' '.join(str(row.get('message') or '').split())[:140]}")
    return [*out, *([f"and {len(rows) - SHOWN} more"] if len(rows) > SHOWN else [])], "" if rows else "SonarCloud lists no open bug or vulnerability; look at the maintainability"


def age(sha: str, file: str, line: int) -> str:
    """Whether LINE of FILE came with the commit SHA: only then could its pull request have shown the finding."""
    owner, name = hzlib.CORE.split("/")
    data = hzlib.ghj("api", "graphql", "-f", f"query={BLAME}", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"sha={sha}", "-f", f"path={file}", default=None)
    try:
        ranges = data["data"]["repository"]["object"]["blame"]["ranges"]
        commit = next(row["commit"] for row in ranges if row["startingLine"] <= line <= row["endingLine"])
        oid, day = str(commit["oid"]), str(commit["committedDate"])[:10]
    except (KeyError, TypeError, StopIteration):
        return "how old the line is cannot be read"
    return "a new line of this commit" if oid == sha else f"an old line ({oid[:8]} of {day}), so only a new way to it: its pull request could not show it"


def red(q: Any) -> str:
    """Why the build timer waits: main's newest judged ratings are red; '' when they are not."""
    found = q.load().get(STATE) or {}
    return f"the Sonar ratings of main at {str(found.get('sha'))[:8]} are red (run {found.get('run')}): sm alarm list" if found.get("alarm") else ""


def tick(q: Any) -> None:
    found = judged(q)
    before = q.load().get(STATE) or {}
    if found is None:
        return
    run, jobs, ended = found
    if ended == "success":
        if before.get("alarm"):
            q.wire.clear_alarm(KEY)
            q.log(f"main's Sonar ratings are A again: run {run['databaseId']} at {run['headSha'][:8]}")
        q.update(**{STATE: {"run": run["databaseId"], "attempt": run["attempt"], "sha": run["headSha"]}})
        return
    if not ended:
        if before.get("alarm"):
            q.wire.raise_alarm(KEY, "ALERT", before["alarm"])  # it holds
        return
    lines, why = findings(run["headSha"])
    scan = next((job.get("id") for job in jobs if job["name"] == SCAN), None)
    again = f"gh run rerun {run['databaseId']} -R {hzlib.CORE} " + (f"--job {scan}" if scan else f'with its job "{SCAN}"')
    text = (f"main's Sonar ratings are red at {run['headSha'][:8]} (run {run['databaseId']}, attempt {run['attempt']}): {'; '.join(lines) or why}. Two ways out: "
            f"a fix (its PR: sm queue add N --fixes-main), or, for a false alarm, close it with a written reason (a row for file and rule, then sm review sonar --apply) "
            f"and run the scan again: {again} (the ratings job alone judges the old analysis). No build is cut until then")
    q.update(**{STATE: {"run": run["databaseId"], "attempt": run["attempt"], "sha": run["headSha"], "alarm": text}} if lines or not why.startswith("SonarCloud does not")
             else {STATE: {"alarm": text, "run": 0, "attempt": 0, "sha": run["headSha"]}})  # SonarCloud is asked again at the next tick
    if before.get("alarm") != text:
        q.log(text)
    q.wire.raise_alarm(KEY, "ALERT", text)
