"""What `sm status --runners` read about the machines, kept for `sm flow`, which asks nobody."""

from __future__ import annotations

import sys
from typing import Any

from . import names, record

FILE = "machines.json"


def keep(view: Any, now: float) -> None:
    """Keep what `sm status --runners` just read; a failure is no failure of that command."""
    try:
        record.keep(record.folder() / FILE, seen(view, now))
    except Exception as error:
        print(f"sm: the machines were not kept for sm flow: {error!r}", file=sys.stderr)


def seen(view: Any, now: float) -> dict[str, Any]:
    """The machines and their jobs, as far as the flow shows them."""
    hosts = []
    for host in view.hosts or []:
        point = host.history[-1] if host.history else None
        offered = 0 if host.availability == "offline" else round(point.available) if point is not None else host.slots
        hosts.append({"name": host.name, "label": host.label, "availability": host.availability, "places": offered, "why": (host.reasons or [""])[0]})
    jobs = [{"job": job.job, "repo": names.word(job.repo), "pr": job.pr, "branch": job.branch, "host": job.host, "runner": job.runner, "started": job.started}
            for job in view.jobs_now if job.host]
    return {"at": now, "hosts": hosts, "jobs": jobs}
