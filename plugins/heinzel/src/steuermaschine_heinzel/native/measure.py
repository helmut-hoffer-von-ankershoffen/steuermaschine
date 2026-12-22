"""The one measurement function of builds, release candidates and releases (`collect`), behind `sm status --releases`.

`sm status`, the hz plugin's page and card, its REST route and its MCP tool all read this answer, so they show the same
numbers under the same names. The reads are `measure_lib/sources.py`, the arithmetic `measure_lib/compute.py`, the
contract `measure_lib/model.py` and docs/status-releases.md. Two parts come from answers sm already keeps: the runner
wait from the last `sm status --metrics`, hz's samples from `performance.jsonl`. Nothing is typed in; the marks are the dated
changes of the process in the file status_process_marks_file.
"""

from __future__ import annotations

import contextvars
import json
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from steuermaschine.native import runtime

from .. import state as statedir
from .check_lib import suite
from .flakes_lib import first_try, ledger
from .flakes_lib.reads import Reads
from .measure_lib import compute, sources, token_links, token_records, tokens
from .measure_lib.model import DayValue, Mark, Measure, ReleaseMeasurements, TokenUse
from .performance_lib import history

ANSWER = "release-measurements.json"
HISTORY = "history"  # per measure and day the value, kept when the day has left the window that is computed
WINDOW = 14
KEPT_DAYS = 180


class MeasureSettings(BaseModel):
    """Settings of the measurements, a mixin of the plugin's table."""

    status_measure_since: str = Field("2026-12-13", description="`sm status --releases`: the first day that is measured (Europe/Berlin).")
    status_process_marks_file: Path | None = Field(None, description="`sm status --releases`: dated changes of the process for the charts, TOML rows `[[mark]] date text` and, when known, `time`; "
                                                                     "none: config/process-marks.toml of the records checkout (queue_records_dir), when it is there.")


def setting(settings: Any, name: str) -> Any:
    value = settings.get(name)
    return MeasureSettings.model_fields[name].default if value is None else value


def _minute(row: dict[str, Any]) -> str:
    """The moment of a mark that has a time (`time = "14:03"`, Europe/Berlin), in UTC."""
    return compute._utc(datetime.fromisoformat(f"{row['date']}T{row['time']}").replace(tzinfo=sources.BERLIN).timestamp()) if row.get("time") else ""


def marks(settings: Any, since: str) -> tuple[list[Mark], str]:
    """(the marks since SINCE, why the file could not be read)."""
    records = settings.get("queue_records_dir")
    named = setting(settings, "status_process_marks_file")
    path = Path(str(named)).expanduser() if named else Path(str(records)).expanduser() / "config" / "process-marks.toml" if records else None
    if path is None or (not named and not path.is_file()):
        return [], ""
    try:
        rows = tomllib.loads(path.read_text(encoding="utf-8")).get("mark", [])
        return sorted((Mark(date=str(r["date"]), text=str(r["text"]), at=_minute(r)) for r in rows if str(r["date"]) >= since), key=lambda m: m.date), ""
    except (OSError, ValueError, KeyError, TypeError) as error:
        return [], f"process marks: {error}"


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def with_history(reader: sources.Sources, found: list[Measure], days: list[str]) -> None:
    """Put the kept values of days before the window in front, and keep today's answer for later."""
    kept = reader.remembered(HISTORY)
    kept = kept if isinstance(kept, dict) else {}
    for m in found:
        rows = {str(k): v for k, v in (kept.get(m.key) or {}).items() if isinstance(v, dict)}
        rows.update({d.date: {"value": d.value, "n": d.n} for d in m.days if d.value is not None or d.date not in rows})
        kept[m.key] = dict(sorted(rows.items())[-KEPT_DAYS:])
        older = [DayValue(date=day, value=row.get("value"), n=int(row.get("n") or 0)) for day, row in kept[m.key].items() if day < days[0]]
        m.days = [*older, *m.days]
    reader.remember(HISTORY, kept)


def token_use(settings: Any, state: Path, rows: list[dict[str, Any]] | None, merged: list[dict[str, Any]], versions: list[compute.Version] | None, changes: list[compute.Merge],
              days: list[str], now: float) -> TokenUse:
    """The tokens part, from Claude Code's records in the folder of the setting asks_transcripts_dir (the coordinator's sessions and their agents)."""
    folder = settings.get("asks_transcripts_dir")
    if not folder:
        return TokenUse(gap="no folder with usage records is set (setting asks_transcripts_dir)")
    try:
        runs = token_records.read(Path(str(folder)).expanduser(), sources.bounds(days[0])[0] - sources.DAY)
    except OSError as error:
        return TokenUse(gap=f"the usage records could not be read ({type(error).__name__})")
    known = None if rows is None else token_links.links(rows, merged, state)
    return tokens.collect(runs, known, versions, changes, token_links.merged_per_day(state), days, now)


def collect(w: Any, tracker_rows: Callable[[], tuple[list[dict[str, Any]], str]], keep: float) -> ReleaseMeasurements:
    """The answer, at most KEEP seconds old. W: the plugin's `probes.World`; TRACKER_ROWS: every issue, or why not."""
    from .queue_lib import core_facts
    from .status_lib import metrics
    from .tasks_lib import schema

    now, settings, folder = w.now(), w.settings, Path(w.state_dir)
    saved = _json(folder / ANSWER)
    if keep > 0 and isinstance(saved, dict) and now - float(saved.get("at") or 0) < keep:
        try:
            return ReleaseMeasurements.model_validate(saved["answer"])
        except (KeyError, ValueError):
            pass
    since = str(setting(settings, "status_measure_since"))
    days = sources.days(since, now, WINDOW)
    providers: Any = runtime().providers
    reader = sources.Sources(w.gh, w.repo, folder / "measurements", now)
    start = sources.bounds(days[0])[0]
    with ThreadPoolExecutor(4) as pool:
        def ask(read: Callable[[], Any]) -> Any:
            return pool.submit(contextvars.copy_context().run, read)

        asked = ask(lambda: reader.releases(start)), ask(lambda: reader.merged(days)), ask(lambda: reader.runs(days, core_facts.ci_file())), ask(tracker_rows)
        released, merged, runs, (issues, why_issues) = (future.result() for future in asked)
    aggregate = core_facts.aggregate()
    rows: list[dict[str, Any]] | None = None if why_issues or not issues else issues
    remembered = reader.remembered("candidates")
    seen = {str(t) for t in remembered} if isinstance(remembered, list) else set()
    candidates = seen | {str(r.get("tagName")) for r in released or [] if compute.PLAIN.fullmatch(str(r.get("tagName")))
                         and (r.get("isPrerelease") or any(a.get("name") == compute.RECORD for a in (r.get("releaseAssets") or {}).get("nodes") or []))}
    if candidates != seen:
        reader.remember("candidates", sorted(candidates))
    versions = compute.versions(released or [], candidates)
    changes = compute.merges([r for part in merged.values() for r in part or []], aggregate)
    all_runs = [r for part in runs.values() for r in part or []]
    unread_runs, unread_merges = ([d for d, part in found.items() if part is None] for found in (runs, merged))
    pr_runs = sorted((r for r in all_runs if r.get("event") == "pull_request"), key=lambda r: str(r.get("createdAt")), reverse=True)
    tries = None if len(unread_runs) == len(days) else tries_of(w, providers, pr_runs, aggregate)
    sightings = [(float(row["at"]), str(row["test"])) for row in ledger.rows(statedir.path(ledger.FILE)) if row["at"] >= start]
    refused = [(float(r.get("at") or 0), key) for key in providers.store.keys(suite.FAILED) if (r := providers.store.load(suite.FAILED, key)) and r.get("retried") and float(r.get("at") or 0) >= start]
    trees = reader.trees(str(r.get("headSha") or "") for r in all_runs)
    samples = history.read(folder / history.FILE, start)
    results = [
        compute.lead_time(changes, versions, days, now, stable=False, missing=unread_merges),
        compute.builds_per_hour(versions, days, now),
        compute.lead_time(changes, versions, days, now, stable=True, missing=unread_merges),
        compute.candidates_released(versions, candidates, days),
        *compute.bugs_on_stable(rows, versions, days, now, schema.metadata),
        compute.open_bugs(rows, days, now),
        compute.hz_performance(samples, versions, days),
    ]
    if released is None:
        results = [m if m.key in ("bugs_on_stable", "open_bugs") else compute.unread(m, "GitHub did not list the releases") for m in results]
    kept_metrics = _json(folder / "status-metrics.json")
    kept_metrics = kept_metrics if isinstance(kept_metrics, dict) else {}
    levers = [
        compute.first_try(tries, days),
        compute.tested_twice(all_runs, trees, days, now, unread_runs),
        compute.runner_wait(kept_metrics.get("metrics"), days, float(kept_metrics["at"]) if kept_metrics.get("at") else None, now),
        compute.flaky_tests(ledger.top(statedir.path(ledger.FILE), now), sightings, tries, days, suite.began(providers.store)),
        compute.faults_before(rows, tries, refused, days, schema.metadata, unread_runs),
    ]
    spent = token_use(settings, folder, rows, [r for part in merged.values() for r in part or []], None if released is None else versions, changes, days, now)
    with_history(reader, [*results, *levers, *spent.headline, *spent.measures], days)
    parts = compute.time_parts(versions, changes, sources.receipts(statedir.path("release")), now)
    known = [p for p in parts if p.minutes is not None]
    dated, why_marks = marks(settings, since)
    unknown = [*reader.unknown, *([f"issues: {why_issues or 'the tracker answered an empty list'}"] if rows is None else []), *([why_marks] if why_marks else [])]
    hour = metrics.working_start(now)
    answer = ReleaseMeasurements(read_at=compute._utc(now), since=since, channels=compute.channels(None if released is None else versions, now), results=results, levers=levers, time_parts=parts,
                                 tokens=spent, longest_part=max(known, key=lambda p: p.minutes or 0).name if known else "", marks=dated, unknown=unknown,
                                 builds_last_hour=None if released is None else sum(1 for v in versions if v.from_main and hour <= v.published <= now))
    if keep > 0 and released is not None:
        path = folder / ANSWER
        path.parent.mkdir(parents=True, exist_ok=True)
        draft = path.with_suffix(".tmp")
        draft.write_text(json.dumps({"at": now, "answer": answer.model_dump(mode="json")}), encoding="utf-8")
        draft.replace(path)
    return answer


def tries_of(w: Any, providers: Any, runs: list[dict[str, Any]], aggregate: str) -> list[first_try.FirstTryDay]:
    """The PR checks green at the first try per day, by the rules of `sm status --metrics` (status_first_try_*)."""
    from .status import StatusSettings

    folder = w.settings.get("ci_flakes_cache_dir")
    reads = Reads(providers.commands, w.repo, Path(str(folder)).expanduser() if folder else statedir.path("cache") / "flakes")
    outside, here = (list(w.settings.get(name) or StatusSettings.model_fields[name].default) for name in ("status_first_try_outside_jobs", "status_first_try_here_jobs"))
    heads = {str(run.get("headSha")) for run in runs}
    flaky = {row["test"] for row in ledger.rows(statedir.path(ledger.FILE)) if w.now() - row["at"] <= ledger.DAYS * 86400}
    left = {sha: suite.why_left(row) for sha in heads if (row := providers.store.load(suite.LEFT, sha))}
    return first_try.collect(runs, reads.attempt, reads.known, aggregate=aggregate, outside=outside, here=here, left=left,
                             flaky=flaky, proven={sha for sha in heads if providers.store.load(suite.HEADS, sha)})


def headline(state_dir: Path) -> str:
    """Bare `sm status`: builds, last candidate and last release of the last answer (no read of its own); "" before the first."""
    saved = _json(state_dir / ANSWER)
    try:
        return f"{ReleaseMeasurements.model_validate(saved['answer']).headline()}  (sm status --releases)" if isinstance(saved, dict) else ""
    except (KeyError, ValueError):
        return ""
