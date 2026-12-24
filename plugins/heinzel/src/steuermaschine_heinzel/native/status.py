"""status: the hourly view. The merge gate per repository, the focused slot usage, and every open pull request
grouped ready, needs work, pending, held and draft. Read-only.

The gate is in status_lib/gate.py, the table in status_lib/table.py. The slot sizes come from the probe `go` uses.
"""

from __future__ import annotations

import contextvars
import json
import socket
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
from pydantic import BaseModel, Field

from steuermaschine import journal as core_journal
from steuermaschine import runners
from steuermaschine.engine import Refuse
from steuermaschine.github.sonar import Sonar, urllib_fetch
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from .. import state as statedir
from . import driver, measure, performance
from .check_lib import suite
from .flakes_lib import first_try, ledger
from .flakes_lib.reads import Reads
from .go import world
from .go_lib import legacy, probes
from .measure_lib.model import ReleaseMeasurements
from .release_lib import rc
from .status_lib import activity, gate, goals, metrics, owner, prstats, prtable, table

DEFAULT_REPOS = {"heinzel": "", "heinzel-plugins": "plugins ", "heinzel-acme": "acme "}


class StatusSettings(BaseModel):
    """Settings of `sm status` (mixin of the plugin's settings table)."""

    status_repos: dict[str, str] = Field(default=DEFAULT_REPOS,
                                         description="Repositories of the pull request table (same owner as `repo`): name -> prefix of its keys in the action table.")
    status_gate_repos: list[str] = Field(default=list(DEFAULT_REPOS), description="Repositories whose merge gate is read (Sonar, coverage badge, ruleset).")
    status_gate_notes: dict[str, str] = Field(default={}, description="Repositories without a readable gate: name -> the one line shown for it.")
    status_doc_cap_bytes: int = Field(16 * 1024, description="`sm status --write`: refuse growth past this size; archive older checkpoints and log lines. Existing excess may remain with a warning.")
    status_keep_checkpoints: int = Field(3, description="`sm status --write`: the newest checkpoints that stay in the tracking document.")
    status_pr_repos: list[str] = Field(default=prtable.DEFAULT_REPOS, description="Repositories of `sm status --prs` and the owner update (same owner as `repo`).")
    status_stats_repos: list[str] | None = Field(None, description="Repositories of `sm status --stats`: NAME (same owner as `repo`) or OWNER/NAME. Unset: status_pr_repos.")
    status_bead_repos: dict[str, str] = Field(default={"core": "heinzel", "plugin": "heinzel-plugins", "sm": "steuermaschine", "management": "heinzel-management"},
                                              description="`sm status --activity`: a bead's repo label -> its repository (NAME, same owner as `repo`, or OWNER/NAME); "
                                                          "an unmapped label stays as it is.")
    status_activity_cache_seconds: int = Field(60, description="`sm status --activity`: how long a complete answer is reused (0: read every time).")
    status_metrics_cache_seconds: int = Field(300, description="`sm status --metrics`: how long a complete answer is reused (0: read every time).")
    status_first_try_outside_jobs: list[str] = Field(default=["Sonar *", "Dependency audit", "Dependency review"], description="`sm status --metrics`: CI jobs whose "
                                                     "failure is an outside service's, not the change's (patterns), for the PR runs green at the first try.")
    status_first_try_here_jobs: list[str] = Field(default=["Test (ubuntu-*", "Coverage*", "Lint*", "Conventional commits", "Build", "Plugin template", "Secret scan"],
                                                  description="`sm status --metrics`: CI jobs whose failure `sm check` or the full local suite can show before the "
                                                              "push (patterns); any other failing job runs only in CI.")
    status_vm_cores: int = Field(4, description="`sm status --metrics`: cores of one runner VM, for the idle core-minutes of the VM utilization goal.")
    status_decisions_file: Path | None = Field(None, description="The owner's open decisions, one per line (`- [ ] text`; `- [x]` is closed); `sm status --owner` lists the open ones.")
    status_runner_hosts: dict[str, str] = Field(default={}, description="`sm status --runners --host NAME`: NAME -> its SSH destination, "
                                                                   "or `localhost` for this Mac. Unset: the hosts file's ssh alias, else NAME itself.")
    status_runner_labels: list[str] = Field(default=[], description="`sm status --runners`: the self-hosted labels that count, the shared one first. "
                                                                   "Unset: Core's (heinzel-mac, heinzel-mac-release, heinzel-mac-ci and the host labels).")
    status_runner_gate: str = Field(default="", description="`sm status --runners`: the repository variable that switches the self-hosted runners on. Unset: SELF_HOSTED_MAC.")


class StatusGate(Model):
    repo: str
    sonar: str = ""
    coverage: str = ""
    required: list[str] = []
    not_yet: list[str] = []
    marks: list[str] = []  # NOT A | RED | BYPASS | NO RULESET: what to act on; RULESET UNREAD: GitHub did not answer
    note: str = ""  # a repository without a readable gate: why

    def line(self) -> str:
        return gate.gate_line(self.model_dump())


class StatusSlots(Model):
    used_bytes: dict[str, int]
    limit_bytes: dict[str, int]
    free_bytes: int
    heads_left: int
    source: str = "live"  # live | cache (the last hourly read, when GitHub did not answer)

    def line(self) -> str:
        return table.slot_line(self.used_bytes)


class StatusPr(Model):
    pr: str  # "#390", "plugins #38"
    number: int
    group: str  # ready | needs work | pending | held | draft
    summary: str
    state: str  # GitHub's merge state
    failing: str  # failing checks that hold it, comma separated
    age: str  # of the head commit
    action: str
    owner: str  # NO OWNER when the action table has no row
    updated: str


class Status(Model):
    """The hourly view: merge gate, focused slots, pull requests."""

    gate: list[StatusGate] = []
    slots: StatusSlots | None = None
    prs: list[StatusPr] = []
    stale: list[StatusPr] = []  # unchanged for more than six hours
    no_owner: list[str] = []
    unknown: list[str] = []  # what could not be read, with the reason
    this_host: driver.ThisHost | None = None  # this Mac's role from config/hosts.toml
    rate_limit: runners.RateLimit | None = None  # the shared GitHub account's remaining budget
    rc: str = ""  # the release candidates in one line, from the last `sm status --metrics`
    releases: str = ""  # builds last hour, last candidate and last release in one line, from the last `sm status --releases`
    first_try: str = ""  # PR runs green at the first try in one line, from the last `sm status --metrics`
    tracker: list[str] = []  # the tracker's sync per Mac (TRACKER, or ALARM past coord_tracker_sync_alarm_minutes)
    read_only: bool = True
    written: list[str] = []  # `--write`: what was moved and written
    view: str = Field("table", exclude=True)  # table | markdown | stale
    check: bool = Field(False, exclude=True)
    now: float = Field(0.0, exclude=True)

    def render(self) -> list[str]:
        unknown = [f"UNKNOWN  {u}" for u in self.unknown]
        if self.view == "stale":
            now = datetime.fromtimestamp(self.now, UTC)
            return [f"{r.pr}  unchanged {table.age(r.updated, now)}  {r.owner}  {r.summary}" for r in self.stale] + unknown
        markdown = self.view == "markdown"
        head = ([self.this_host.line()] if self.this_host else []) + self.tracker
        head = [*head, ""] if head and not markdown else []
        lines = [g.line() for g in self.gate] + ([self.slots.line()] if self.slots else []) + [x for x in (self.releases, self.rc, self.first_try) if x]
        out = [*head, "**Merge gate**", "", *[("- " if markdown else "") + line for line in lines], ""]
        out += table.render([p.model_dump() for p in self.prs], markdown).split("\n")
        while out and not out[-1]:
            out.pop()
        budget = [self.rate_limit.line()] if self.rate_limit is not None and not markdown else []
        return out + unknown + budget + ([f"NO OWNER: {', '.join(self.no_owner)}"] if self.check and self.no_owner else []) + [f"WRITTEN  {w}" for w in self.written]

    @property
    def exit_code(self) -> int:
        return 1 if self.check and self.no_owner else 0


def fetch_prs(gh: Any, owner: str, repo: str) -> tuple[list[dict[str, Any]], str]:
    data, why = gh.try_json(["api", "graphql", "-f", f"query={table.QUERY}", "-F", f"owner={owner}", "-F", f"repo={repo}"], timeout=30)
    if why:
        return [], f"could not list {repo}: {why}"
    try:
        return [table.normalise(n) for n in data["data"]["repository"]["pullRequests"]["nodes"]], ""
    except (KeyError, TypeError):
        return [], f"could not list {repo}: no pull requests in the answer"


def slots(w: probes.World) -> tuple[StatusSlots | None, str]:
    source = "live"
    try:
        sizes = probes.probe_slots(w)
    except (RuntimeError, KeyError, TypeError) as exc:
        cached = legacy.slot_sizes_cache(w.state_dir)
        if cached is None:
            return None, f"focused slots: {exc}"
        sizes, source = {str(k): int(v) for k, v in cached["sizes"].items()}, "cache"
    free = table.slot_free(sizes)
    return StatusSlots(used_bytes={n: sizes.get(n, 0) for n in table.SLOT_NAMES}, limit_bytes=dict(table.SLOT_LIMITS), free_bytes=free,
                       heads_left=free // table.HEAD_BYTES, source=source), ""


class PrTable(Model):
    """`sm status --prs`: every open pull request of every repository, over gh, nothing stored."""

    rows: list[prtable.PrRow] = []
    unknown: list[str] = []

    def render(self) -> list[str]:
        return prtable.render(self.rows) + [f"UNKNOWN  {u}" for u in self.unknown]


def collect_prs(w: probes.World) -> PrTable:
    owner_name = w.repo.split("/")[0]
    now = datetime.fromtimestamp(w.now(), UTC)
    repos = list(w.settings.get("status_pr_repos") or prtable.DEFAULT_REPOS)
    with ThreadPoolExecutor(max_workers=4) as pool:
        got = list(pool.map(lambda repo: prtable.fetch(w.gh, owner_name, repo, now), repos))
    return PrTable(rows=[r for rows, _ in got for r in rows], unknown=[why for _, why in got if why])


RUNNER_LABELS = ("heinzel-mac", "heinzel-mac-release", "heinzel-mac-ci", "mini-pro", "mini", "air")
"""Core's self-hosted labels: the shared one, release jobs (heinzel-mac-release since 12-12), CI jobs, then the host
labels (a job that asked for one host)."""
RUNNER_GATE = "SELF_HOSTED_MAC"
GOLDEN_CONFIG = "research/mini-pro-runner/config.sh"  # in the management checkout: GOLDEN_VERSION is the latest image
RUNNER_PROFILE = runners.Profile(labels=RUNNER_LABELS, gate_variable=RUNNER_GATE)


def runner_profile(settings: dict[str, Any]) -> runners.Profile:
    """Core's labels and gate variable, or the settings' own."""
    return runners.Profile(labels=tuple(settings.get("status_runner_labels") or RUNNER_LABELS),
                           gate_variable=str(settings.get("status_runner_gate") or RUNNER_GATE))
HOSTS_FILE = "config/hosts.toml"
"""The Macs of the setup, in the management checkout (queue_records_dir)."""


def not_the_driver() -> bool:
    """This Mac is named in hosts.toml and another Mac drives: it spares the shared GitHub budget when it runs low."""
    return not driver.current().drives


def collect_runners(w: probes.World, hosts: list[str] | None = None, md: bool = False, jobs: bool = False) -> runners.RunnersView:
    """`sm status --runners`: steuermaschine-runners with Core's labels and the management checkout's hosts file; one
    read-only call per host, all at once; finished runs cached in the state directory. No lock."""
    records = w.settings.get("queue_records_dir")
    view = runners.gather(w.gh, w.sh, w.repo, w.now(), cache=Path(w.state_dir) / "status-runner-jobs.json", profile=runner_profile(w.settings),
                          hosts_file=Path(str(records)).expanduser() / HOSTS_FILE if records else None, hosts=hosts,
                          destinations=dict(w.settings.get("status_runner_hosts") or {}), here=socket.gethostname(),
                          spare=not_the_driver(),
                          golden_config=Path(str(records)).expanduser() / GOLDEN_CONFIG if records else None)
    view.markdown, view.jobs = md, jobs
    if not hosts:
        from .flow_lib import machines as flow_machines  # here: the guard of every agent's command loads this file

        flow_machines.keep(view, w.now())  # for `sm flow`, which asks nobody
    return view


def collect_stats(w: probes.World, repo: str | None = None) -> prstats.PrStats:
    """`sm status --stats`: reads GitHub (one search document per page), the queue's state file and main's latest run. No lock."""
    from . import why

    owner_name = w.repo.split("/")[0]
    names = [prstats.full_name(owner_name, r) for r in (w.settings.get("status_stats_repos") or w.settings.get("status_pr_repos") or prtable.DEFAULT_REPOS)]
    if repo:
        picked = [n for n in names if repo.lower() in (n.lower(), n.split("/")[-1].lower())]
        if not picked:
            raise Refuse(f"--repo {repo}: not one of {', '.join(n.split('/')[-1] for n in names)}", "sm status --stats", code=2)
        names = picked
    now = w.now()
    with ThreadPoolExecutor(max_workers=2) as pool:
        searched = pool.submit(prstats.fetch, w.gh, names, now)
        runs = pool.submit(probes.main_runs, w, 1) if w.repo.lower() in {n.lower() for n in names} else None
        nodes, whys = searched.result()
        data = legacy.queue_state(w.state_dir)
        main_ok = {w.repo.lower(): why.main_green(why.main_run(runs.result()), str(data.get("blocked") or ""))} if runs else {}
    holds = (legacy.merge_frozen(w.state_dir), legacy.release_holds(w.state_dir))
    return prstats.build(nodes, names, now, data, holds, main_ok, whys)


def first_try_days(w: probes.World, now: float) -> list[first_try.FirstTryDay] | None:
    """Core's PR runs green at the first try, per day of the last week, newest first; None when GitHub did not answer."""
    from .queue_lib import core_facts

    providers: Any = runtime().providers
    folder = w.settings.get("ci_flakes_cache_dir")
    reads = Reads(providers.commands, w.repo, Path(str(folder)).expanduser() if folder else statedir.path("cache") / "flakes")
    runs = reads.pr_runs(first_try.since(now))
    if runs is None:
        return None
    defaults = StatusSettings.model_fields
    outside, here = (list(w.settings.get(name) or defaults[name].default) for name in ("status_first_try_outside_jobs", "status_first_try_here_jobs"))
    flaky = {row["test"] for row in ledger.rows(statedir.path(ledger.FILE)) if now - row["at"] <= ledger.DAYS * 86400}
    red = {str(run.get("headSha")) for run in runs if first_try.first_try(run) is False}
    return first_try.collect(runs, reads.attempt, reads.known, aggregate=core_facts.aggregate(), outside=outside, here=here, flaky=flaky,
                             proven={sha for sha in red if providers.store.load(suite.HEADS, sha)},
                             left={sha: suite.why_left(row) for run in runs if (row := providers.store.load(suite.LEFT, sha := str(run.get("headSha"))))})


def collect_metrics(w: probes.World) -> metrics.Metrics:
    """`sm status --metrics`: one search of the pull requests merged in 7 days and the Core publication history; kept for status_metrics_cache_seconds."""
    s = w.settings
    owner_name = w.repo.split("/")[0]
    names = [prstats.full_name(owner_name, r) for r in (s.get("status_stats_repos") or s.get("status_pr_repos") or prtable.DEFAULT_REPOS)]
    now = w.now()
    keep = float(s.get("status_metrics_cache_seconds") or 0)
    path = Path(w.state_dir) / "status-metrics.json"
    try:
        saved = json.loads(path.read_text())
        if (keep > 0 and saved.get("driver_clock") and saved.get("rc_history_checked") and saved.get("stable_metrics")
                and now - float(saved.get("at", 0)) < keep):
            return metrics.Metrics.model_validate(saved["metrics"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    searched = prstats.searches(names, now)["merged"]
    from .queue_lib import core_facts, hzlib
    from .release_lib import ios

    try:
        gate_name = core_facts.aggregate()
    except Exception as error:  # the policy could not be read: the green-to-merged figures are then not computable
        gate_name = ""
        problems = [f"CI aggregate check: {error}"]
    else:
        problems = []

    def read_runners() -> dict[str, Any] | None:
        try:
            return collect_runners(w, [], False, False).model_dump(mode="json")
        except Exception as error:
            problems.append(f"runners: {error}")
            return None

    def testflight(version: str) -> str:
        receipt = ios.read_receipt(Path(w.state_dir), version) or {}
        return ios.delivered_at(receipt)  # the END of the step that put the build before testers, not its start

    def read_first_try() -> list[Any] | None:
        try:
            days = first_try_days(w, now)
        except Exception as error:
            problems.append(f"PR checks green at the first try: {error}")
            return None
        if days is None:
            problems.append("PR checks green at the first try: GitHub did not list the runs")
        return days

    with ThreadPoolExecutor(max_workers=4) as pool:
        tried = pool.submit(contextvars.copy_context().run, read_first_try)
        nodes = pool.submit(prstats.fetch_kind, w.gh, "merged", searched, metrics.DOC)
        published = pool.submit(activity.core_publications, w.gh, w.repo, now)
        runners_view = pool.submit(contextvars.copy_context().run, read_runners)
        found, why_merged = nodes.result()
        releases, history_error = published.result()
        runners_data = runners_view.result()
        tries = tried.result()

    def upload_accepted(version: str) -> str:
        return ios.accepted_at(ios.read_receipt(Path(w.state_dir), version) or {})

    tags = [(r.tag, r.published_at) for r in releases]
    plain = {r.tag for r in releases if r.candidate}
    candidates = [tag for tag, _ in tags if rc.is_candidate(tag, plain)][:metrics.LAST_RELEASES]
    requests = rc.request_history(w, runtime().providers.store, candidates, problems)
    samples = Path(w.state_dir) / "status-metrics-samples.json"
    store = goals.load(samples)
    goals.retain_requests(store["g1"], requests, [(tag, published) for tag, published in tags if tag in candidates], plain)
    if history_error:
        problems.append(f"build publication counts: {history_error}")
    rc_view = collect_rc(w, w.repo, tags, now, testflight, problems, requests, history_error, plain)
    found_metrics = metrics.build(found, releases, w.repo, now, [u for u in (why_merged, *problems) if u], gate=gate_name,
                                  plugins_repo=hzlib.PLUGINS if hzlib.PLUGINS.lower() in {n.lower() for n in names} else "", runners=runners_data,
                                  cores=int(s.get("status_vm_cores") or 4), store=store, testflight=testflight, rc=rc_view,
                                  accepted=upload_accepted, started=lambda tag, published: rc.requested_at(requests, rc.epoch(published), tag),
                                  first_try=tries, flaky=ledger.top(statedir.path(ledger.FILE), now))
    goals.save(samples, store)
    if keep > 0 and not found_metrics.unknown:
        activity._write(path, {"at": now, "driver_clock": True, "rc_history_checked": True, "stable_metrics": True,
                               "metrics": found_metrics.model_dump(mode="json")})
    return found_metrics


def first_try_line(state_dir: Path) -> str:
    """Bare `sm status`: the first-try headline of the last `sm status --metrics` answer (no read of its own); "" before the first."""
    try:
        saved = json.loads((state_dir / "status-metrics.json").read_text())
        line = first_try.headline([first_try.FirstTryDay.model_validate(day) for day in (saved.get("metrics") or {}).get("first_try") or []])
    except (OSError, ValueError, AttributeError, TypeError):
        return ""
    return f"{line}  (sm status --metrics)" if line else ""


def this_mac() -> list[rc.Mac]:
    found = driver.this_host()
    return rc.this_mac(runtime().providers.store, found.name if found else "")


def collect_rc(w: probes.World, repo: str, tags: list[tuple[str, str]], now: float, testflight: Any, problems: list[str],
               requests: list[dict[str, Any]] | None = None, history_error: str = "", plain: Collection[str] = ()) -> rc.RcView | None:
    """The RC view of `sm status --metrics`: the newest published RC, or Core's readiness for the first one."""
    from .release_lib import ios

    try:
        return rc.view(w.gh, repo, tags, now, goals.pypi_upload, testflight, requests or [], this_mac(),
                       lambda version: ios.mapping(ios.read_receipt(Path(w.state_dir), version)),
                       lambda version: ios.accepted_at(ios.read_receipt(Path(w.state_dir), version) or {}), history_error, plain)
    except Exception as error:  # the other figures stand without it
        problems.append(f"builds: {error}")
        return None


def rc_line(state_dir: Path) -> str:
    """Bare `sm status`: the RC headline of the last `sm status --metrics` answer (no read of its own); "" before the first."""
    try:
        saved = json.loads((state_dir / "status-metrics.json").read_text())
        found = (saved.get("metrics") or {}).get("rc") if saved.get("driver_clock") and saved.get("rc_history_checked") else None
    except (OSError, ValueError, AttributeError):
        found = None
    if not isinstance(found, dict):
        return ""
    try:
        return f"Newest build  {rc.RcView.model_validate(found).headline()}  (sm status --metrics)"
    except ValueError:
        return ""


def collect_activity(w: probes.World) -> activity.Activity:
    """`sm status --activity`: GitHub (two searches and the open pull requests per repository, at once) and the tracker, cached."""
    from .tasks_lib import beads, schema

    s = w.settings
    owner_name = w.repo.split("/")[0]
    names = [prstats.full_name(owner_name, r) for r in (s.get("status_stats_repos") or s.get("status_pr_repos") or prtable.DEFAULT_REPOS)]
    mapped = {label: prstats.full_name(owner_name, name) for label, name in dict(s.get("status_bead_repos") or {}).items()}
    now = w.now()

    def read() -> activity.Activity:
        unknown: list[str] = []

        def opened(owner: str, repo: str) -> tuple[list[dict[str, Any]], str]:
            return fetch_prs(w.gh, owner, repo)

        with ThreadPoolExecutor(max_workers=2) as pool:
            tracked = pool.submit(contextvars.copy_context().run, tracker_rows)
            keep = activity.RELEASES_KEEP if float(s.get("status_activity_cache_seconds") or 0) > 0 else 0
            published = pool.submit(activity.releases, w.gh, names, now, Path(w.state_dir) / "status-releases.json", keep)
            prs, merged, why = activity.pull_requests(w.gh, names, now, opened)
            rows, why_beads = tracked.result()
            released, releases_cut, why_releases = published.result()
        if not rows and not why_beads:  # rc 0 and no bead at all: a fresh or wrong database, not a count of zero
            why_beads = "the tracker answered an empty list (a new or wrong database?)"
        unknown += why_releases
        unknown += why + ([f"beads: {why_beads}"] if why_beads else [])
        tracker = beads.Tracker(runtime()) if rows else None
        vocab = schema.load()
        part, closed = activity.beads(rows, now, lambda label: mapped.get(label, label), set(vocab.raw["labels"]["repo"]),
                                      lambda row: schema.kind_of(row, vocab) or str(row.get("issue_type") or ""), tracker.prefix if tracker else "")
        part = activity.unread(part) if why_beads else part
        return activity.Activity(prs=prs, releases=released, releases_cut=releases_cut,
                                 beads=part, trend=activity.trend(now, merged, closed), read_at=datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                 unknown=unknown)

    return activity.cached(Path(w.state_dir) / "status-activity.json", float(s.get("status_activity_cache_seconds") or 0), now, read)


def tracker_rows() -> tuple[list[dict[str, Any]], str]:
    """Every bead of the tracker (every status), or why it could not be read."""
    from .tasks_lib import beads

    try:
        tracker = beads.Tracker(runtime())
        return tracker.jl("all", strict=True), ""
    except Refuse as exc:
        return [], exc.message


def collect_owner(w: probes.World, since: str) -> owner.OwnerUpdate:
    from .tasks_lib import beads

    s = w.settings
    owner_name = w.repo.split("/")[0]
    now = w.now()
    try:
        began = owner.since_of(since, now)
    except ValueError as exc:
        raise Refuse(f"--since {since!r}: {exc}", "sm status --owner --since 2h", code=2) from None
    repos = list(s.get("status_pr_repos") or prtable.DEFAULT_REPOS)
    unknown: list[str] = []
    prs = collect_prs(w)
    unknown += prs.unknown
    releases, why = owner.releases_since(w.gh, owner_name, repos, began)
    unknown += why
    today, yesterday, why_merged = owner.merged_counts(w.gh, owner_name, repos, now)
    unknown += [why_merged] if why_merged else []
    counts: dict[str, int] = {}
    try:
        tracker = beads.Tracker(runtime())
        counts = {"open": len(tracker.jl("open")), "in progress": len(tracker.jl("in_progress")), "blocked": len(tracker.jl("blocked")), "ready": len(tracker.jl(ready=True))}
    except Refuse as exc:
        unknown.append(f"beads: {exc}")
    path = s.get("status_decisions_file")
    decisions, source = owner.read_decisions(Path(str(path)).expanduser() if path else None)
    return owner.OwnerUpdate(now=owner.stamp(now), since=owner.stamp(began), releases=releases, repos=[owner.repo_summary(r, prs.rows) for r in repos], beads=counts,
                             main_ci=owner.main_ci_line(probes.main_runs(w, 1), now), merged_today=today, merged_yesterday=yesterday, decisions=decisions,
                             decisions_source=source, unknown=unknown)


def tracker_sync() -> list[str]:
    """The tracker's sync per Mac (local reads only: the kv rows of this Mac's copy, and its sync state); nothing when no
    tracker is configured."""
    from .tasks_lib import sync

    try:
        found = sync.TrackerSync.of(runtime())
    except Refuse:
        return []
    return found.view().lines()


def collect(w: probes.World, view: str = "table", check: bool = False) -> Status:
    s = w.settings
    fetch = getattr(runtime().providers, "extra", {}).get("http_fetch") or urllib_fetch  # the one HTTP GET function; a test injects a fake
    owner = w.repo.split("/")[0]
    prefixes: dict[str, str] = dict(s.get("status_repos") or DEFAULT_REPOS)
    gate_repos: list[str] = [] if view == "stale" else list(s.get("status_gate_repos") or [])
    notes: dict[str, str] = dict(s.get("status_gate_notes") or {})
    unknown: list[str] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        listed = pool.map(lambda repo: fetch_prs(w.gh, owner, repo), prefixes)
        advisory = pool.map(lambda repo: gate.advisory_checks(w.gh, f"{owner}/{repo}"), prefixes)
        gates = pool.map(lambda repo: gate.gate_row(Sonar(f"{owner}_{repo}", fetch=fetch, clock=w.clock), fetch, w.gh, owner, repo), gate_repos)
        slot = pool.submit(slots, w) if view != "stale" else None
        prs = {}
        for repo, (items, why) in zip(prefixes, listed, strict=True):
            prs[repo] = items
            unknown += [why] if why else []
        ignored = dict(zip(prefixes, advisory, strict=True))
        read = list(gates)
        unknown += [row.pop("unknown") for row in read if row["unknown"]]
        gate_rows = [StatusGate(**{k: v for k, v in row.items() if k != "unknown"}) for row in read] + [StatusGate(repo=repo, note=note) for repo, note in notes.items()]
        usage, why = slot.result() if slot else (None, "")
        unknown += [why] if why else []
    try:
        path = s.get("go_pr_actions_file")
        actions = legacy.pr_actions(Path(str(path)).expanduser() if path else None)
    except (OSError, ValueError) as exc:
        actions = {}
        unknown.append(f"the action table is unreadable: {exc}")
    now = datetime.fromtimestamp(w.now(), UTC)
    rows = table.rows(prs, actions, now, prefixes, ignored)
    return Status(gate=gate_rows, slots=usage, prs=[StatusPr(**r) for r in rows], stale=[StatusPr(**r) for r in table.stale(rows, now)],
                  no_owner=[r["pr"] for r in rows if r["owner"] == "NO OWNER"], unknown=unknown, view=view, check=check, now=w.now(), this_host=driver.this_host(),
                  rate_limit=runners.rate_limit(w.gh), rc=rc_line(Path(w.state_dir)) if view != "stale" else "",
                  releases=measure.headline(Path(w.state_dir)) if view != "stale" else "",
                  first_try=first_try_line(Path(w.state_dir)) if view != "stale" else "",
                  tracker=tracker_sync() if view != "stale" else [])


@native("status", writes=True, writes_if="write", replaces=("hz-status",), help=H(
    "The hourly view: required checks and quality gate per repository, every open pull request with its action and owner.",
    "Use for the hourly owner update and the handoff, and when you need every open pull request on one screen.",
    "without --write nothing (GitHub reads only). With --write: caps the tracking document (older checkpoints and log lines move to"
    " the dated log file) and writes the hourly facts; with --write --live also commits and pushes the handoff.",
    "sm status            (markdown: sm status --md; all repositories: sm status --prs; the 2-hourly owner update: sm status --owner; every hour: sm status --write --live)",
    "sm why NUMBER for one pull request under Needs work.",
    "The first lines are the required checks and quality gate: Sonar ratings, coverage, what main requires. `<<< NOT A`, `RED`, `BYPASS` or\n"
    "`NO RULESET` is what to act on. Then `Focused slots`: bytes used per registry variable and about how many heads\n"
    "still fit. Then the pull requests, grouped Ready, Needs work, Pending, Held and Draft. A failing `review` check and a\n"
    "diagnostic `Focused ...` run never put a pull request under Needs work; the checks merge-gate and coverage-floor\n"
    "do only once main requires them. A pull request without a row in the action table prints NO OWNER.\n"
    "--write takes over the hourly update, the handoff and the checkpoint upkeep (the old `doc hour`, `doc handoff`): the\n"
    "tracking document cannot grow beyond status_doc_cap_bytes; existing excess may remain with a warning.\n"
    "The checkpoint has at most 25 lines, three items per list, clipped to 160 characters; full facts append to the dated\n"
    "log on every successful write. Older checkpoints and log lines are archived; status_keep_checkpoints stay.\n"
    "--prs: one table over gh of every repository (setting status_pr_repos): merge state, CI (the advisory review check and\n"
    "Focused runs never count), Sonar, unresolved review threads, age as a duration, author. Nothing is stored.\n"
    "--owner [--since 2h]: the owner update, rendered from reads only: releases since the time, pull requests per repository,\n"
    "issue counts, main's CI, merges today against yesterday, and the open lines of the decisions file (status_decisions_file).\n"
    "--stats [--repo NAME]: pull request statistics over status_stats_repos (else status_pr_repos); the first line is `open PRs: N`.\n"
    "Per repository: open, drafts, bots, age (<1d, 1-2d, 2-7d, >7d), CI (green, red, pending, none), mergeable, behind,\n"
    "conflicting, queued; merged and closed unmerged in 24h and 7d. Then the median time open->merge over 7d and how many\n"
    "merges of 7d have a red head CI now; WHY counts the first reason of `sm why PR` per open PR; then one line per open PR.\n"
    "It reads one GitHub search per page, the queue's state file without its lock and main's latest run.\n"
    "--metrics [--format json]: is development accelerating? Historical metrics with a 7-day reference, trend and target.\n"
    "(1) Stable Core release PR open to GitHub publication, last 10 median with CI, merge wait and publication stages, <= 20 min.\n"
    "(1b) Core PR merge to the next stable release, 24 h median, <= 60 min. (2) PR open to merge, 24 h median, <= 15 min.\n"
    "(3) Green to merged, 24 h median, <= 2 min. (4) CI runs per merged PR, 24 h mean, <= 1.3.\n"
    "(5) Merged PRs per 24 h, >= 30. (5b) Stable Core releases and builds published on GitHub per 24 h, >= 8.\n"
    "(5c) PR checks green at the first try, >= 90 %, per day with the causes of the others: own (sm check or the full suite\n"
    "would have shown it), flaky, outside (Sonar and the like), ci-only (nothing here repeats it), unread; and the FLAKY tests of\n"
    "the local suite in 14 days. One run list per answer, jobs and logs of at most 8 new red runs, kept for good.\n"
    "One search of the PRs merged in 7 days and Core's GitHub publication history, kept for\n"
    "status_metrics_cache_seconds (default 300). Contract: docs/status-metrics.md. Then (6) the newest build:\n"
    "its stages to published (public pre-release, wheel attested, Mac app signed and notarized, PyPI, TestFlight) and\n"
    "its G1 clock, or `No builds published yet` with what is missing; bare `sm status` shows its headline.\n"
    "--releases: builds, release candidates and releases measured, by one function that the hz plugin, REST and MCP read too: the\n"
    "seven results (lead time to Dev and to Stable, builds per hour, release candidates that became a release, bugs that reached Stable\n"
    "and hours until fixed there, open bugs, hz itself) and the levers (PR checks green at the first try, minutes testing the same\n"
    "tree twice, waiting for a runner, flaky tests, faults found before a build), where the time of a build goes, the channels and\n"
    "the dated changes of the process. A gap is shown as a gap. Finished days are read once. Contract: docs/status-releases.md.\n"
    "--activity: today (since local midnight) and this week (the last 7 days): pull requests merged and opened, open ones\n"
    "ready, needs work, pending and held, with URL and reason; issues opened and closed, open by priority and kind, the oldest open\n"
    "P0/P1; per repository (status_stats_repos, else status_pr_repos; issue repo labels via status_bead_repos); and 14 days\n"
    "of merges and closed issues. Two GitHub searches, the open PRs and one tracker read at once; reused for\n"
    "status_activity_cache_seconds (default 60).\n"
    "--performance: hz on every host over the last 30 days, one sample per half hour from the controller's history: command\n"
    "start, one operation, API response, memory and mean CPU of the web and daemon services, with version, channel and load.\n"
    "A value that could not be read is null with its reason; a host that was off has no sample. Contract: docs/status-performance.md.\n"
    "--runners [--host NAME]...: the Core repository's self-hosted runners (online or offline, busy or idle) and its variable\n"
    "SELF_HOSTED_MAC; the jobs running now on the shared label heinzel-mac; the macOS jobs of the last 24 h, self-hosted and\n"
    "hosted, with duration, wait and runner; the hosted macOS queue; over 7 days the waits for a runner and, for green jobs\n"
    "whose name ran on both sides, the median duration and wait, self-hosted against hosted. GitHub reads only; finished runs are kept in the state directory. Each --host NAME\n"
    "(up to 4; `localhost` is this host) adds a VM host over one read-only SSH call: VMs, free disk, supervisor, ledger tail.\n"
    "Without --host: every runner host of config/hosts.toml in the management checkout (queue_records_dir), in parallel.\n"
    "Each host gets its availability, computed here: offline, gated (memory, AC power, idle, drain), busy or idle, with\n"
    "its VM slots, runners online and jobs of 24 h; softnet without setuid root is a warning.\n"
    "`--format json` is a stable contract: docs/status-runners.md."))
def status(md: bool = typer.Option(False, "--md", help="Markdown tables, for the handoff document."),
           check: bool = typer.Option(False, "--check", help="Exit 1 when a pull request has no owner."),
           stale: bool = typer.Option(False, "--stale", help="Only the pull requests unchanged for more than six hours."),
           write: bool = typer.Option(False, "--write", help="Cap the tracking document and write the hourly facts (local)."),
           live: bool = typer.Option(False, "--live", help="With --write: also commit and push the handoff."),
           prs: bool = typer.Option(False, "--prs", help="One table of the open pull requests of every repository: state, CI, Sonar, unresolved threads, age, author."),
           owner_update: bool = typer.Option(False, "--owner", help="The 2-hourly owner update: releases, pull requests per repository, issues, main CI, merges, open decisions."),
           since: str = typer.Option("2h", "--since", metavar="TIME", help="With --owner: releases since 2h, 90m, 1d or an ISO time with its zone."),
           stats: bool = typer.Option(False, "--stats", help="Pull request statistics: open PRs by age, CI, merge state, queue and reason; merges and closes of 24h and 7d."),
           repo: str | None = typer.Option(None, "--repo", metavar="NAME", help="With --stats: only this repository (NAME or OWNER/NAME)."),
           show_activity: bool = typer.Option(False, "--activity", help="Pull requests and issues moved today and this week, open PRs by state, 14 days of merges and closed beads; fast and cached."),
           show_metrics: bool = typer.Option(False, "--metrics", help="Is development accelerating: goals G1-G3 and five lead-time and throughput metrics, each with value, 7-day figure and target."),
           show_releases: bool = typer.Option(False, "--releases", help="Builds, release candidates and releases measured: seven results and their levers, each with target, trend and cases."),
           show_performance: bool = typer.Option(False, "--performance", help="hz on every host over the last 30 days: response times, memory and CPU of its services, per version."),
           runners_view: bool = typer.Option(False, "--runners", help="The self-hosted runners and their jobs: online, busy, running now, last 24 h, waits, 7-day speed against hosted."),
           jobs: bool = typer.Option(False, "--jobs", help="With --runners: the full job tables, VMs and ledgers (the default is one line per Mac)."),
           host: list[str] | None = typer.Option(None, "--host", metavar="NAME", help="With --runners: also the VM host NAME over SSH (VMs, disk, supervisor, ledger); repeat for each host, up to 4.")
           ) -> Status | PrTable | owner.OwnerUpdate | prstats.PrStats | activity.Activity | runners.RunnersView | metrics.Metrics | performance.Performance | ReleaseMeasurements:
    if host and not runners_view:
        raise Refuse("--host goes with --runners", "sm status --runners --host NAME", code=2)
    if jobs and not runners_view:
        raise Refuse("--jobs goes with --runners", "sm status --runners --jobs", code=2)
    if show_releases:
        if prs or owner_update or write or md or check or stale or stats or repo or show_activity or show_metrics or show_performance or runners_view or live:
            raise Refuse("--releases is a view of its own; nothing goes with it", "sm status --releases", code=2)
        w = world()
        return measure.collect(w, tracker_rows, float(w.settings.get("status_metrics_cache_seconds") or 0))
    if show_performance:
        if prs or owner_update or write or md or check or stale or stats or repo or show_activity or show_metrics or runners_view or live:
            raise Refuse("--performance is a view of its own; nothing goes with it", "sm status --performance", code=2)
        return performance.collect()
    if runners_view:
        if prs or owner_update or write or check or stale or stats or repo or show_activity or show_metrics:
            raise Refuse("--runners is a view of its own; only --host and --md go with it", "sm status --runners", code=2)
        if host and len(host) > runners.MAX_HOSTS:
            raise Refuse(f"--host at most {runners.MAX_HOSTS} times", "sm status --runners --host NAME", code=2)
        return collect_runners(world(), host, md, jobs)
    if show_metrics:
        if prs or owner_update or write or md or check or stale or stats or repo or show_activity or live:
            raise Refuse("--metrics is a view of its own; nothing goes with it", "sm status --metrics", code=2)
        return collect_metrics(world())
    if show_activity:
        if prs or owner_update or write or md or check or stale or stats or repo:
            raise Refuse("--activity is a view of its own; nothing goes with it", "sm status --activity", code=2)
        return collect_activity(world())
    if repo and not stats:
        raise Refuse("--repo goes with --stats", "sm status --stats --repo NAME", code=2)
    if stats and (prs or owner_update or write or md or check or stale):
        raise Refuse("--stats is a view of its own; only --repo goes with it", "sm status --stats", code=2)
    if stats:
        return collect_stats(world(), repo)
    if live and not write:
        raise Refuse("--live goes with --write", "sm status --write --live", code=2)
    if prs and owner_update:
        raise Refuse("--prs and --owner are two views; pick one", "sm status --owner", code=2)
    if (prs or owner_update) and write:
        raise Refuse("--write goes with the plain status view", "sm status --write", code=2)
    if owner_update:
        return collect_owner(world(), since)
    if prs:
        return collect_prs(world())
    found = collect(world(), "stale" if stale else "markdown" if md else "table", check)
    if write:
        found.written = write_document(live, found)
        found.read_only = False
    return found


@native("pr stats", help=H(
    "Pull request statistics over every configured repository: the same as `sm status --stats`.",
    "Use when you typed `sm pr stats`; the visible name is `sm status --stats`.",
    "nothing (read-only).",
    "sm status --stats", "sm why PR for one pull request"))
def pr_stats(repo: str | None = typer.Option(None, "--repo", metavar="NAME", help="Only this repository (NAME or OWNER/NAME).")) -> prstats.PrStats:
    return collect_stats(world(), repo)


BEGIN = "<!-- sm status --write: begin (generated; do not edit) -->"
END = "<!-- sm status --write: end -->"


CHECKPOINT_LINES = 25  # the most lines `sm status --write` puts into the tracking document; the full facts go to the log file
LINE_WIDTH = 160
SHOWN = 3  # lines of one list (release, alarms, owner asks) kept in the checkpoint


def state_block(found: Status, now: float, archive: Path | None = None) -> tuple[str, str]:
    """(the checkpoint for the tracking document, the full facts for the dated log file). The checkpoint is at most
    CHECKPOINT_LINES lines of LINE_WIDTH characters: counts and the first lines of release, status view, alarms and
    owner asks, and where the rest is. The facts come from the same reads as `sm status`, `sm why` and `sm alarm list`."""
    from steuermaschine.native import call

    from . import alarm

    def release_status(line: bool = False) -> Any:  # through the registry of the runtime: an import would widen the reach of every writer
        return call(next(c for c in runtime().commands() if getattr(c, "path", "") == "release status"), line=line)

    def lines(read: Any) -> list[str]:
        try:
            return [line for line in read() if line.strip()]
        except Exception as error:
            return [f"unknown: {type(error).__name__}: {error}"[:200]]

    shown = found.model_copy(update={"view": "markdown", "check": False, "written": []})
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d %H:%M UTC")
    parts = {"Release": lines(lambda: release_status(line=False).render()) or ["no release in flight"],
             "Status": [line for line in shown.render() if line.strip()],
             "Alarms": lines(lambda: alarm.alarm_list(check=False).render()),
             "For the owner": lines(alarm.owner_asks) or ["nothing open"]}
    where = f"full facts: {archive.parent.name}/{archive.name}" if archive else "full facts: the dated log file"
    full = "\n".join([f"### State facts {stamp}", *(f"**{name}**\n" + "\n".join(f"- {line}" for line in items) for name, items in parts.items())])
    out = [BEGIN, f"## State now (written by `sm status --write` at {stamp}; {where})"]
    for name, items in parts.items():
        out += [f"- **{name}** ({len(items)})", *(f"  - {item.removeprefix('- ')[:LINE_WIDTH]}" for item in items[:SHOWN])]
        out += [f"  - ... {len(items) - SHOWN} more" for _ in range(len(items) - SHOWN > 0)]
    out = [*out[:CHECKPOINT_LINES - 1], END]
    return "\n".join(out), full


def place(text: str, block: str) -> str:
    """The document with the state section replaced, or inserted before the work instructions (`## 6.`), else at the end."""
    if BEGIN in text and END in text:
        head, rest = text.split(BEGIN, 1)
        return head + block + rest.split(END, 1)[1]
    lines = text.split("\n")
    at = next((i for i, line in enumerate(lines) if line.startswith("## 6.")), len(lines))
    return "\n".join([*lines[:at], block, "", *lines[at:]])


def write_document(live: bool, found: Status | None = None) -> list[str]:
    """Render the state section, cap the tracking document, then the hourly facts; with `live` the handoff commit and push."""
    from .coord_lib.base import document, journal_lock, log_file
    from .handoff_lib import hour, snapshot
    from .status_lib import cap

    rt: Any = runtime()
    s = rt.settings
    path = document(s)
    limits = cap.Cap(limit=int(s.get("status_doc_cap_bytes") or 16 * 1024), keep=int(s.get("status_keep_checkpoints") or 3))
    now = rt.providers.clock.now()
    archive = log_file(s, now)
    block, facts = state_block(found or Status(), now, archive)
    out: list[str] = []

    def change(text: str) -> tuple[str, str]:
        placed = place(text, block)
        capped, moved = cap.apply(placed, limits)
        if len(capped.encode()) > limits.limit and len(capped.encode()) > len(text.encode()):  # never grow a document past its cap
            raise Refuse(f"{path.name} would grow to {len(capped.encode())} bytes, over the cap of {limits.limit}: nothing written. "
                         "Shorten non-checkpoint content or raise status_doc_cap_bytes in the project settings.", "sm self config")
        return capped, moved or "\n"  # archive full facts on every successful write, even when the checkpoint is unchanged

    def keep(moved: str) -> None:  # under the journal lock, after cap validation and before replacing the document
        archive.parent.mkdir(parents=True, exist_ok=True)
        with archive.open("a", encoding="utf-8") as handle:
            handle.write(f"\n{facts}\n")
            if moved.strip():
                handle.write(f"\n## Moved from {path.name} by sm status --write\n\n{moved}\n")

    text, capped = core_journal.rewrite(path, change, keep, [journal_lock(s)])
    # Everything this command writes into the project's state is written: the hourly facts below only read GitHub (for
    # minutes under load) and write the handoff into the records checkout. A promote no longer waits for them.
    from steuermaschine.native import writers_done

    writers_done()
    out.append(f"{path.name}: state section written; {len(text.encode())} -> {len(capped.encode())} bytes" +
               (f"; older checkpoints and log lines moved to {archive}" if len(capped) < len(place(text, block)) else ""))
    if (size := len(capped.encode())) > limits.limit:
        out.append(f"{path.name} is {size} bytes, over the cap of {limits.limit}: the rest is not checkpoints or log; shorten it by hand")
    try:
        done = hour.build(rt, rt.commands(), not live, include_local_commits=False)
    except snapshot.StepFailed as stop:
        raise Refuse(str(stop), "sm status --write") from None
    return out + [line for line in done.render()[:3]]
