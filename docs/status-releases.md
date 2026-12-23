# `sm status --releases`: the JSON contract

One function (`native/measure.py`, `collect`) measures builds, release candidates and releases. `sm status --releases`, the
heinzel-sm plugin's page "Releases" and Today card, its REST route and its MCP tool read this answer: the same numbers
under the same names. `contract` is 1; field names never change, new ones may be added.

```sh
sm status --releases
sm --format json status --releases
```

Words: a **build** is every version cut from main (until the first candidate under a plain number exists, a release was
itself cut from main and counts as a build too). A **release candidate** has a plain number and may become the release
unchanged. A **release** is a promoted candidate: the same files, from its promotion on (`promotion.json` on the GitHub release). Channels: Dev, Beta, Stable. Days are Europe/Berlin.

| Field | Meaning |
| --- | --- |
| `builds_last_hour`, `builds_target` | builds of the last 60 minutes of working time (07:00 to 23:00), null when GitHub did not list the releases |
| `channels[]` | `name`, `version` ("" for none yet), `published_at`, `age_hours`, `url`, `note`. Beta keeps a promoted candidate until the next one comes (`note` says so) |
| `results[]`, `levers[]` | the measures below |
| `time_parts[]`, `longest_part` | where the time of a build goes, in order: `name`, `minutes` (median of the last 7 days, null when no build says it), `n`. `cut` and `focused checks` need sm's receipt of the release pull request's CI: a build cut on its own release branch has none, so these two rest on the builds that do |
| `tokens` | what the work costs in tokens, below |
| `marks[]` | dated changes of the process (`date`, `text`, and `at` in UTC when the minute is known) from `config/process-marks.toml` of the records checkout, for the charts |
| `since`, `read_at`, `unknown[]` | the first measured day, when it was read (UTC), what could not be read |

A measure: `key`, `name`, `unit`, `better` (`lower` or `higher`), `target` (null: none), `window` (what `value` covers), `value`,
`slowest_tenth` (null under ten values), `n`, `met` (null without a target or a value), `trend` (`better`, `worse`, `flat`,
`unknown`: the last 7 days against the 7 before, 5 % band, three days with a value needed on each side), `days[]` (`date`, `value`, `n`,
oldest first), `cases[]` (`id`, `title`, `url`, `at`, `value`, `unit` when it is not the measure's own, `note`, for hz also `figures` and `worse`; at most 40), `note`, `gap`,
`next_step`. **A gap is a gap:** a day or value without data, or that could not be read, is null, never 0 and never met, and `gap` says why.

| Result (`key`) | Definition | Target |
| --- | --- | --- |
| `lead_time_dev` | minutes from a merge to the publication of the first build that contains it (its base on main is not older; a Dev build is tagged on the change itself), by day of publication | <= 15 |
| `builds_per_hour` | builds published in working time per working hour of the day | >= 4 |
| `lead_time_stable` | hours from a merge to the first release that contains it, for a promoted candidate until its promotion (`promotion.json` on the release); a withdrawn release counts as none; also not met while a merged change waits longer than 48 h | <= 48 |
| `candidates_released` | of the decided candidates, the percent that became a release (undecided: newer than the last release) | none; under half says the builds are too weak |
| `bugs_on_stable` | P0 and P1 bugs of the product (repo core, apple, desktop or plugin; not ci, queue or flaky) that a person met on a release, last 7 days; what was met on a candidate before its promotion does not count | 0 |
| `stable_fix_hours` | hours from such a report to the release published after its fix; not met while one has no release with the fix | <= 4 |
| `open_bugs` | open bugs at the end of each day (`n`: new ones); the cases are the open P0 and P1, oldest first | none |
| `hz_performance` | the start time of the newest measured build; `cases[]` per version and host with every figure, `worse` names those more than 10 % above the last release **on the same host** (times only from samples without high load) | none; not met when one is worse |

| Lever (`key`) | Definition | Target |
| --- | --- | --- |
| `first_try` | percent of PR checks green at the first try, newest day; causes and cases as in docs/status-metrics.md | >= 90 |
| `tested_twice` | wall minutes of CI runs on a tree that an earlier run of the same kind (full, macOS lane, daily) had passed | 0 |
| `runner_wait` | median minutes a self-hosted job waited in 24 h, from the last `sm status --metrics`, on the day it was read (no value when that is over a day ago); `cases[]`: how busy each host is | <= 1 |
| `flaky_tests` | tests that failed in the full local suite and passed alone, last 14 days; null before this host's first suite | 0 |
| `faults_before_build` | percent of faults stopped before a build: PR checks red by the change's own mistake and refused local suites, against product bugs found on a version or on main. A day whose causes are not read yet has no value. Faults a reviewer found are not recorded yet | none |

## What the work costs in tokens (`tokens`)

Approximate, and marked so. Source: the usage records Claude Code keeps on this host, in the folder of the setting `asks_transcripts_dir`
(the coordinator's sessions and their agents). Read are numbers, the time, the model, the working folder and an agent's type, title and end;
never what was said. A title only serves to find the issue or pull request it names and is in no answer. Tokens of other tools are not in
these records: a day with fewer than 100 calls is a gap, not a cheap day.

**One weighted figure.** Each token counts by its list price: 1 is one new input token of Opus 5.6, there output counts 5, a cache write
1.25 (for an hour 2) and a cache read 0.05. `weights` says it, `plain` has the four kinds unweighted. All figures are millions, of the last 7 days
unless `window` says otherwise.

| Field | Meaning |
| --- | --- |
| `headline[]` | `tokens_per_bead`: all work except coordination, divided by the closed issues; `coordination_per_build`: coordination divided by the builds |
| `measures[]` | the measures below, each like a result, with days and cases; a trend of a quotient compares the two weeks as a whole, and a day with fewer than 3 closed issues or merged pull requests has no value of its own |
| `versions[]` | newest first: `cutting`, the coordination since the version before, null when nothing at all is recorded in between; `contents`, the pull requests in it (`changes`) whose agents name them (`changes_known`), so a lower bound; null when fewer than half are known |
| `beads[]` | the ten issues that cost most: `size`, `status`, `tokens`, `building`, `reviewing`, `other` |
| `roles`, `unattributed` | percent building, reviewing, coordinating (the sessions themselves, chores, shipping) and other; percent of the work that names no issue and no pull request |
| `gap` | why there is nothing |

`tokens_bead_median` (issues whose agents name them, by size), `tokens_per_pr`, `tokens_per_build`, `tokens_per_candidate`, `tokens_per_release`
(all work since the one before; a promoted candidate counts from its promotion on), `tokens_dear_models` (share of Opus and Fable; the cases say who used which model), `tokens_review_round` (with
the rounds per reviewed pull request), `tokens_lost` (agents without an end, earlier runs of the same title), `tokens_cached` (plain tokens).

Left out, because the records cannot say it honestly: rework after the first ready (reviewers name their pull request, builders mostly do not, so
it would look far too large), blocking findings per token (verdicts are not recorded as numbers) and agents that only waited.

Reads: one page of releases with their tag commits, and per day the merged pull requests and the CI runs. A finished day is
read once and kept in `measurements/` of the state directory, so an answer reads today and yesterday (about six calls), plus
the logs of at most 8 red runs that are new. The answer is kept for `status_metrics_cache_seconds`; the values of days that left the
14-day window stay in the history for 180 days.
