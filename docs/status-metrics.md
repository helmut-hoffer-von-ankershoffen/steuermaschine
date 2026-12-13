# `sm status --metrics`: the JSON contract

`sm status --metrics` answers one question: is development accelerating (lead time down, throughput up)? It reads only
what sm reads already: one search of the pull requests merged in the last 7 days (with the `CI OK` completion time and
the CI check suites of each merged head) and the published releases of `sm status --activity` (shared and cached). It
changes nothing. The answer is kept for `status_metrics_cache_seconds` (default 300) in the state directory. The
heinzel-sm plugin's Metrics tile reads `--format json`.

```sh
sm status --metrics
sm --format json status --metrics
```

| Metric (`label`, `key`) | Value | Target |
| --- | --- | --- |
| 1 `lead` | median minutes from the release pull request's opening to the GitHub release, last 10 core releases; `stages` (CI, wait for merge, merge to published) and `not_measured` (bead creation, PyPI upload, TestFlight upload) | <= 20 |
| 2 `open_to_merge` | median minutes PR open to merge, merges of 24 h | <= 15 |
| 3 `green_to_merged` | median minutes from `CI OK` completion to `mergedAt`, merges of 24 h | <= 2 |
| 4 `ci_runs` | mean CI check suites per merged head, merges of 24 h (a lower bound: a rerun inside one suite is not visible) | <= 1.3 |
| 5 `merged_per_day`, 5b `rcs_per_day` | merged PRs and published core releases in 24 h | >= 30, >= 8 |

Each metric has `value`, `week` (the same over 7 days; per day for 5), `trend` (`better`, `worse`, `flat`, `unknown`:
value against week, 5 % band), `target`, `better` (`lower` or `higher`), `met` (null when not computable), `n`, `unit`,
`note`. `releases[]` lists the releases behind metric 1. `unknown[]` names what GitHub did not answer. Field names never
change; new fields may be added.
