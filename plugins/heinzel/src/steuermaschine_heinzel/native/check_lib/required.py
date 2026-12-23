"""Which make targets the PR's CI runs for certain, so that a push may leave their steps to it.

A step may be left to CI only when CI cannot turn green without it. Nothing about that is typed here: the head's own workflow
file is read (`TARGETS`), every job that the aggregate check needs is looked at for the make targets it runs without a
condition, and then the aggregate's own script is run twice as for an ordinary pull request with that one job skipped. Only
when it refuses that, and accepts the same run with the job green, its targets count. A job that may go on after an error
(`continue-on-error`) is green whatever happened: it gives none, like any doubt.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# Runs in the worktree's interpreter, which has PyYAML. A condition that only leaves out the homepage lane is none here: such a
# head changes documents alone and never reaches the steps this is asked for.
TARGETS = """
import json, os, re, subprocess, sys
from pathlib import Path
import yaml
jobs = yaml.safe_load(Path(sys.argv[1]).read_text(encoding="utf-8"))["jobs"]
(last,) = [job for job in jobs.values() if job.get("name") == sys.argv[2]]
judges = [step for step in last["steps"] if "required=(" in str(step.get("run")) and "if" not in step]
def accepts(skipped, core, surface):
    results = json.dumps({job: {"result": "skipped" if job == skipped else "success", "outputs": {}} for job in last["needs"]})
    for step in judges:
        env = {name: "false" for name in step.get("env", {})}
        env |= {"RESULTS": results, "EVENT": "pull_request", "HEAD_REF": "topic", "LANE": "all", "CORE": core, "SURFACE_ONLY": surface}
        if subprocess.run(["bash", "-c", step["run"]], env={"PATH": os.environ["PATH"], **env}, capture_output=True, timeout=30).returncode:
            return False
    return True
KINDS = (("true", "false"), ("false", "true"))
found = []
if judges and all(accepts("", *kind) for kind in KINDS):
    for name in last["needs"]:
        if "continue-on-error" in json.dumps(jobs[name]):  # green although a step failed
            continue
        runs = [str(step.get("run")).strip() for step in jobs[name].get("steps", [])
                if str(step.get("if", "needs.changes.outputs.homepage_only != 'true'")) == "needs.changes.outputs.homepage_only != 'true'"]
        targets = [run.split()[1] for run in runs if re.fullmatch(r"make [a-z-]+", run)]
        if targets and not any(accepts(name, *kind) for kind in KINDS):
            found += targets
print(json.dumps(found))
"""


def targets(sh: Any, wt: Path, workflow: str, aggregate: str) -> list[str]:
    """The make targets of the jobs without which the check AGGREGATE of WORKFLOW (a path in WT) is never green; [] when in doubt."""
    path = wt / workflow
    if not path.is_file():
        return []
    rc, out = sh(["sh", "-c", 'exec "$@" 2>/dev/null', "sh", "uv", "run", "--quiet", "python", "-c", TARGETS, str(path), aggregate], cwd=wt)
    try:
        found = json.loads(out.strip().splitlines()[-1]) if rc == 0 else []
    except (ValueError, IndexError):
        found = []
    return [str(name) for name in found] if isinstance(found, list) else []
