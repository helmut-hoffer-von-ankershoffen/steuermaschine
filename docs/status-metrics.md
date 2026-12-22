# `sm status --metrics`: the JSON contract

`sm status --metrics` answers one question: is development accelerating (lead time down, throughput up)? It reads only
the pull requests merged in the last 7 days (including the `CI OK` completion time and the CI check suites of each
merged head) and pages through Core's published GitHub releases. The answer is kept for `status_metrics_cache_seconds` (default 300) in the state directory. The
heinzel-sm plugin's Metrics tile reads `--format json`.

```sh
sm status --metrics
sm --format json status --metrics
```

| Metric (`label`, `key`) | Value | Target |
| --- | --- | --- |
| 1 `lead` | median minutes from release PR open to GitHub publication, for matching PRs in the 7-day search among the last 10 stable Core releases; `stages` covers CI, wait for merge and merge to publication. `not_measured` lists the events outside this clock (ticket creation, PyPI upload, TestFlight upload) | <= 20 |
| 1b `release_lead` | median minutes from a Core PR's merge to the next stable release published on GitHub, for merges in the last 24 h that have reached a stable publication | <= 60 |
| 2 `open_to_merge` | median minutes PR open to merge, merges of 24 h | <= 15 |
| 3 `green_to_merged` | median minutes from `CI OK` completion to `mergedAt`, merges of 24 h | <= 2 |
| 4 `ci_runs` | mean CI check suites per merged head, merges of 24 h (a lower bound: a rerun inside one suite is not visible) | <= 1.3 |
| 5 `merged_per_day` | merged PRs in the last 24 h | >= 30 |
| 5b `rcs_per_hour` | GitHub publications of stable Core releases (`X.Y.Z`) and RCs (`X.Y.ZrcN`) per working hour: the last 60 minutes of working time (07:00-23:00 Europe/Berlin; the night is skipped). `week` is the week's count over its 112 working hours. `per_day` is the count of the last 24 h, shown as a second figure (`(24 h: N)`) | >= 4 per working hour |
| 5c `first_try` | percent of Core's PR checks (CI runs) whose first attempt was green, newest UTC day with a run; `week` is the last 7 days; `note` names the causes of the others and the top flaky tests of the local suite | >= 90 |
| 6 `rc_g1` | G1 of the newest release candidate (`X.Y.ZrcN`): minutes from its recorded request to the last of its five stages, unknown without a start; `stages` per stage; `note` the RC headline (`No release candidates published yet: ...` with what is missing) | <= 30 |

Each historical metric has `value`, `week` (the same over 7 days; per day for 5, per working hour for 5b), `trend` (`better`, `worse`, `flat`, `unknown`:
value against week, 5 % band), `target`, `better` (`lower` or `higher`), `met` (null when not computable), `n`, `unit`,
`note`. For metric 1, `week` covers all stable Core publications in the past 7 days with a matching PR. `releases[]` lists
the releases behind the last-10 median. `unknown[]` names what GitHub did not answer. Field names never
change; new fields may be added.

`goals[]` (G1 `g1`, G2 `g2`, G3 `g3`): `target`, `stretch` (G1 20 min, G2 5 min), `latest`, `median5`, `median10`, `met`, `stretch_met`, `due`, `samples[]` (`id`, `start`, `end`, `minutes`, `value`, `complete`, `note`), and
G3 (VM utilization) counts only the slots a host offers: `window_24h[]` and `window_1h[]` rows (per host label, then `total`) carry `utilization` (job VM-minutes over `offered_minutes`: a slot counts while the host's runner service is up and no gate holds it - AC, idle, memory, drain, supervisor down; time with no sample counts as offered unless a reason is logged), `utilization_raw` (over `raw_minutes`, all slots), and `up_minutes`/`job_minutes`/`idle_core_minutes` as before; the hourly samples use the offered figure.

`first_try[]` (newest day first): `day` (UTC), `runs` (PR runs whose first attempt ended; one cancelled by a newer push does not count), `green`, `causes`: `own` (`sm check` or the full local suite can show it), `flaky` (a rerun passed, or its tests are in the local ledger), `outside` (only jobs of an outside service, setting `status_first_try_outside_jobs`), `ci-only` (no job this machine repeats, setting `status_first_try_here_jobs`, or its tests passed here on the same commit), `unread` (jobs not read yet: at most 8 new red runs per answer; kept for good), `cases[]` (`run_id`, `branch`, `cause`, `jobs`, `tests`): the runs behind the number. `flaky[]`: `test`, `count`, `last_at`, `max_load`, `issue`: tests that failed in the full local suite and passed alone, last 14 days.

`rc` (null when not read): `newest` (null before the first RC: `tag`, `version`, `promoted_at` once a candidate with a plain number is the release, `start`, `start_kind`, `end`, `minutes`, `published`, `accepted`, `met`, `stretch_met`, `stages[]` with `name`, `done`, `at`, `detail`; PUBLISHED when the pre-release is public, the wheel attested, the signed and notarized Mac app on it, the wheel on PyPI and TestFlight delivered to the internal group), `checks[]` (only without an RC: Core's cut job and each owner setting, `state` `ok`, `missing` or `unknown`, with `needs`). Bare `sm status` prints its headline from the last answer.

`published_1h` and `published_7d` count distinct GitHub RC tags by publication time in the trailing hour and seven days. They are null when release pages are unavailable, incomplete, or inconsistent with a requested tag. `history_error` gives the reason. Both `sm status --metrics` and `sm why X.Y.ZrcN` expose these fields.

Each `macs[]` row identifies the reporting host and source. `follower_version` and `follower_live` come from the stable release follower's saved record. Current `version`, `live`, and `channel` remain unknown when the current installation hasn't been inspected.

`medians` (`7d`, `30d`, `90d`: median minutes of the complete samples that ended in that range, as far as the kept samples reach; null without one).

`sm status --activity` carries `beads.open_bugs_by_priority` and `beads.bug_history[]` (`date`, `P0` to `P3`): the open bugs per priority at the end of each of the last 90 days, rebuilt from the tracker's created and closed times (current priority for every day).


For a release candidate, G1 and metric 6 use the same request and completion time. The driver records the start before
the readiness checks. A retry preserves the original start. For older releases, the first version receipt identifies
the enclosing driver invocation and serves as an estimate when that invocation has rotated out of the log. Stable
releases retain the release PR opening time. The latest candidate determines its own verdict independently of the
historical medians. TestFlight upload acceptance is shown separately from delivery to testers.

The runner wait metric reports median and p90 queue times for self-hosted jobs over one hour and 24 hours.
